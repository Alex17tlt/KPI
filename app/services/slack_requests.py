"""Slack Socket Mode listener for tracking account requests and thread resolutions.

Follows the same single-process lifecycle pattern as `app.services.telegram`:
Socket Mode runs in background threads managed by slack_bolt, while startup
catch-up runs once on a daemon thread so FastAPI startup is never blocked.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import statistics
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Literal, NamedTuple

from pydantic import BaseModel, model_validator
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.engine.calendar import first_date, last_date, local_date, month_name, shift_month, tz, utcnow
from app.llm.client import LLMError, ask, call_json
from app.models import AccountRequest, SlackChannelSync

log = logging.getLogger("kpi.slack")

_ALLOWED_SUBTYPES = (None, "message_changed")
_IGNORED_CHANNEL_TYPES = frozenset({"im", "mpim"})
_YES_RE = re.compile(r"^\s*yes\b", re.IGNORECASE)
_SLACK_MENTION_RE = re.compile(r"<@([A-Z0-9_]+)(?:\|[^>]+)?>")
_NO_WORKER_REASON = "Сотрудник ещё не ответил в треде"
_LLM_FAIL_REASON = "LLM не смог оценить тред"
_PRECEDING_CONTEXT_COUNT = 4
_PRECEDING_FETCH_LIMIT = 20

_lock = threading.Lock()
_handler: Any = None
_startup_thread: threading.Thread | None = None
_stop_event: threading.Event | None = None


def enabled() -> bool:
    return bool(settings.SLACK_BOT_TOKEN and settings.SLACK_APP_TOKEN)


def _with_db(db: Session | None, fn):
    if db is not None:
        return fn(db)
    with SessionLocal() as session:
        return fn(session)


def _llm_model() -> str:
    return settings.SLACK_LLM_MODEL


def _reply_is_yes(raw: str) -> bool:
    cleaned = (raw or "").strip().lstrip("\"'`").strip()
    return bool(_YES_RE.match(cleaned))


def _matches_phrase(text: str, phrases: list[str]) -> bool:
    lowered = (text or "").lower()
    return any(p.lower() in lowered for p in phrases if p)


def _normalize_reaction(name: str | None) -> str:
    if not name:
        return ""
    return name.strip().strip(":").split("::", 1)[0].lower()


def _resolution_reaction_set() -> set[str]:
    return {_normalize_reaction(r) for r in settings.SLACK_RESOLUTION_REACTIONS if _normalize_reaction(r)}


def _find_worker_resolution_reaction(reactions: list[dict[str, Any]] | None) -> str | None:
    """Return the first worker user ID who added a resolution reaction (e.g. ✅), or None."""
    if not reactions:
        return None
    target = _resolution_reaction_set()
    if not target:
        return None
    for reaction in reactions:
        if _normalize_reaction(reaction.get("name")) not in target:
            continue
        for uid in reaction.get("users") or []:
            if uid in settings.SLACK_WORKER_IDS:
                return str(uid)
    return None


def _parent_resolution_reactor(
    client: Any,
    channel_id: str,
    ts: str,
    parent_reactions: list[dict[str, Any]] | None = None,
) -> str | None:
    """Return the worker who put a check mark on the request, fetching the parent if needed."""
    reactor_id = _find_worker_resolution_reaction(parent_reactions)
    if reactor_id is not None:
        return reactor_id
    parent = fetch_parent_message(client, channel_id, ts)
    return _find_worker_resolution_reaction((parent or {}).get("reactions"))


def _mark_resolved(
    req: AccountRequest,
    handler_id: str,
    resolved_at: float,
    resolved_by: str,
) -> None:
    if req.first_response_at is None:
        req.first_response_at = resolved_at
    req.resolved_at = resolved_at
    req.handler_id = handler_id
    req.resolved_by = resolved_by
    req.open_reason = None


def slack_message_url(channel_id: str, ts: str) -> str:
    """Deep link that opens this exact Slack message in the desktop app."""
    return f"slack://channel?team={settings.SLACK_TEAM_ID}&id={channel_id}&message={ts}"


def _parse_ts(ts: Any) -> float | None:
    try:
        return float(ts)
    except (TypeError, ValueError):
        return None


def _is_valid_user_message(msg: dict[str, Any]) -> bool:
    if msg.get("bot_id"):
        return False
    if msg.get("subtype") not in _ALLOWED_SUBTYPES:
        return False
    if not msg.get("user") or not msg.get("ts"):
        return False
    return bool((msg.get("text") or "").strip())


# ── Classification helpers (phrase first, LLM fallback) ──────────────────────

def _is_top_level_message(msg: dict[str, Any]) -> bool:
    ts = msg.get("ts")
    thread_ts = msg.get("thread_ts")
    return not (thread_ts and ts and thread_ts != ts)


def _context_message_text(msg: dict[str, Any]) -> str | None:
    """Return usable top-level text for classification context, or None to skip."""
    if not _is_top_level_message(msg):
        return None
    if msg.get("bot_id"):
        return None
    if msg.get("subtype") not in _ALLOWED_SUBTYPES:
        return None
    text = (msg.get("text") or "").strip()
    return text or None


def _preceding_texts(
    messages: list[dict[str, Any]],
    before_ts: float,
    *,
    inclusive: bool = False,
    limit: int = _PRECEDING_CONTEXT_COUNT,
) -> list[str]:
    """Return up to `limit` preceding top-level texts, oldest first."""
    collected: list[tuple[float, str]] = []
    for msg in messages:
        ts = _parse_ts(msg.get("ts"))
        if ts is None:
            continue
        if ts > before_ts or (ts == before_ts and not inclusive):
            continue
        text = _context_message_text(msg)
        if text:
            collected.append((ts, text))
    collected.sort(key=lambda item: item[0])
    return [text for _, text in collected[-limit:]]


def _format_preceding_context(preceding: list[str] | None) -> str:
    items = [(p or "").strip() for p in (preceding or []) if (p or "").strip()]
    if not items:
        return "Preceding messages: (none)\n"
    lines = ["Preceding messages (oldest first):"]
    for i, text in enumerate(items, 1):
        lines.append(f"{i}. {text}")
    return "\n".join(lines) + "\n"


def _classify_request(text: str, preceding: list[str] | None = None) -> bool | None:
    """Return True/False if classified, or None if the LLM failed transiently."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if _matches_phrase(cleaned, settings.SLACK_REQUEST_PHRASES):
        return True

    prompt = (
        f"{_format_preceding_context(preceding)}"
        f"Message to classify: {cleaned}\n"
        "Does this message represent a request to do something about an account?\n"
        "Use the preceding messages as context. A message that only helps, agrees with, "
        "or comments (like 'а сколько предлагают ?') on an earlier request is NOT a new request.\n"
        "Examples of valid requests:\n"
        "- FB - очень долго прогружается, надо заменить прокси на более бодрый\n"
        "- JET MAGIC - Селфи\n"
        "- Проблема с оплатой\n"
        "- Пусть создадут пиксель по инструкции и назовут его\n\n"
        "Examples that are NOT requests:\n"
        "- AdTrust сделают новый соц или не? (just a question)\n"
        "- Какая-то лажа (just a comment)\n"
        "- А то чет после тех банов мс40 замены так и не дали (Just a clarification after a question - not a request)"
        "- И чет с аккаунтами сейчас опять 0, давайте хотя бы у основных агентов минимум по 5рк держать в руках, если есть возможность. ТЗ +3 или -7, лучше миксовать. (This is a general comment, not a specific request to do something on a specific account.)"
        "- И напомните мне пж вообще какие у нас есть агенты и какие у них условия (just a question)\n"
        "- да да, я тоже вспомнил... (this is a requester just sending a follow-up message in the group. It's not a request to do anything)\n"
        "- another requester suggesting a fix for the request above (helping in the chat, not a new request). Example:"
        "'замените соц пожалуйста. на арабаском анрил сидеть. соц не дает язык поменять и переводчик браузера не справляется.' - it's a real request."
        "Then, another requester sends: 'в адс павере задай язык' - this is not a new request. It's just a different requester trying to help out with advice.\n\n"
        'Reply with "yes" for a request, or "no" in any other case. No other text.'
    )
    try:
        raw = ask(prompt, model=_llm_model(), temperature=0.0)
    except LLMError as exc:
        log.warning("slack is_request LLM failed: %s", exc)
        return None
    return _reply_is_yes(raw)


def is_request(text: str, preceding: list[str] | None = None) -> bool:
    """Return True if a top-level buyer message is an account request."""
    return bool(_classify_request(text, preceding))


def _mentioned_user_ids(text: str) -> set[str]:
    return set(_SLACK_MENTION_RE.findall(text or ""))


def _replace_user_mentions(text: str, names: dict[str, str]) -> str:
    def repl(match: re.Match[str]) -> str:
        uid = match.group(1)
        label = (names.get(uid) or "").strip()
        if label and label != uid:
            return f"@{label}"
        return f"@{uid}"

    return _SLACK_MENTION_RE.sub(repl, text or "")


def _speaker_tag(role: str, user_id: str | None, names: dict[str, str]) -> str:
    uid = str(user_id or "")
    label = (names.get(uid) or "").strip()
    if label and label != uid:
        return f"[{role} @{label}]"
    return f"[{role}]"


def _thread_user_ids(
    request_text: str,
    replies: list[dict[str, Any]],
    requester_id: str | None,
) -> set[str]:
    user_ids = _mentioned_user_ids(request_text)
    if requester_id:
        user_ids.add(str(requester_id))
    for msg in replies:
        uid = msg.get("user")
        if uid:
            user_ids.add(str(uid))
        user_ids.update(_mentioned_user_ids(msg.get("text") or ""))
    return user_ids


def _format_thread(
    request_text: str,
    replies: list[dict[str, Any]],
    *,
    requester_id: str | None = None,
    client: Any = None,
) -> str:
    names = resolve_user_names(
        _thread_user_ids(request_text, replies, requester_id),
        client=client,
    )
    lines = [
        f"{_speaker_tag('requester', requester_id, names)} {_replace_user_mentions(request_text.strip(), names)}"
    ]
    for msg in replies:
        text = (msg.get("text") or "").strip()
        if not text:
            continue
        role = "worker" if msg.get("user") in settings.SLACK_WORKER_IDS else "requester"
        lines.append(
            f"{_speaker_tag(role, msg.get('user'), names)} {_replace_user_mentions(text, names)}"
        )
    return "\n".join(lines)


class ThreadResolution(BaseModel):
    status: Literal["resolved", "open", "cancelled"]
    reason: str

    @model_validator(mode="after")
    def _reason_required_when_open(self) -> ThreadResolution:
        if self.status == "open" and not (self.reason or "").strip():
            raise ValueError("reason is required when status is open")
        return self


class ResolutionCheck(NamedTuple):
    method: Literal["phrase", "llm"] | None
    reason: str | None = None
    cancelled: bool = False
    failed: bool = False


def is_resolved(
    request_text: str,
    replies: list[dict[str, Any]] | None,
    latest_reply_text: str,
    *,
    check_phrases: bool = True,
    client: Any = None,
    requester_id: str | None = None,
) -> ResolutionCheck:
    """Return whether the thread looks resolved, cancelled, or still open."""
    if (
        check_phrases
        and settings.SLACK_RESOLUTION_PHRASES
        and _matches_phrase(latest_reply_text, settings.SLACK_RESOLUTION_PHRASES)
    ):
        return ResolutionCheck("phrase")

    if replies is None:
        return ResolutionCheck(None)

    transcript = _format_thread(
        request_text, replies, requester_id=requester_id, client=client
    )
    prompt = (
        "Below is an account request from a Slack channel and its thread replies.\n"
        "Has the initial [requester] request been fulfilled/resolved, cancelled, or is it still open?\n"
        "status=resolved if the request is actually completed (done, sent, replaced, issued, fixed, solution provided etc.).\n"
        'A [requester] confirmation such as "Спасибо", "Отлично", or "Работает, спасибо" after a [worker] result '
        "also means the request is done.\n"
        "If [worker] provides a solution (new proxies, for example), but the requester has not reacted or confirmed it - consider it status=resolved.\n"
        "One resolved example:\n"
        "[requester] @Анастасия попроси пожалуйста кинуть линку на эту почту. не ищет по домену.\n"
        "[worker] https://inboxes.com/\n"
        "[requester] Спасибо\n"
        "This is resolved: the worker sent the requested link and the requester confirmed.\n"
        "status=cancelled if the original requester or another requester withdraws the request, "
        "says it is no longer needed, or the issue/relevance disappeared.\n"
        "Cancelled example:\n"
        "[requester] Нужен новый прокси на FB\n"
        "[requester] уже не надо, само заработало\n"
        "This is cancelled: the requester said the request is no longer needed.\n"
        "status=open if the worker is only acknowledging, checking, asking a follow-up question, "
        "saying it is in progress, or if the outcome is still unclear.\n"
        "Return JSON only, with this schema:\n"
        '{"status": "resolved"|"open"|"cancelled", "reason": "short Russian explanation"}\n'
        "If status is open, reason is required and must explain why the request is not done yet.\n"
        "If status is resolved or cancelled, reason may be a short confirmation.\n\n"
        f"{transcript}"
    )
    try:
        verdict = call_json(
            [{"role": "user", "content": prompt}],
            ThreadResolution,
            model=_llm_model(),
            temperature=0.0,
        )
    except LLMError as exc:
        log.warning("slack is_resolved LLM failed: %s", exc)
        return ResolutionCheck(None, _LLM_FAIL_REASON, failed=True)
    if verdict.status == "resolved":
        return ResolutionCheck("llm")
    if verdict.status == "cancelled":
        return ResolutionCheck(None, (verdict.reason or "").strip() or None, cancelled=True)
    return ResolutionCheck(None, verdict.reason.strip())


def _delete_cancelled_request(session: Session, req: AccountRequest, *, via: str) -> None:
    log.info(
        "slack request cancelled channel=%s ts=%s via=%s",
        req.channel_id, req.ts, via,
    )
    session.delete(req)
    session.commit()


# ── Slack Web API helpers ────────────────────────────────────────────────────

def _slack_call(fn, /, **kwargs):
    """Call a Slack Web API method, honoring HTTP 429 Retry-After headers."""
    max_attempts = 5
    for attempt in range(max_attempts):
        try:
            return fn(**kwargs)
        except Exception as exc:
            resp = getattr(exc, "response", None)
            status = getattr(resp, "status_code", None)
            getter = getattr(resp, "get", None)
            err = getter("error") if callable(getter) else None
            if status == 429 or err == "ratelimited":
                headers = getattr(resp, "headers", None) or {}
                retry_after = headers.get("Retry-After") or headers.get("retry-after")
                try:
                    delay = max(1.0, min(float(retry_after), 60.0))
                except (TypeError, ValueError):
                    delay = min(2.0 * (attempt + 1), 30.0)
                if attempt + 1 < max_attempts:
                    log.warning(
                        "slack rate limited on %s; retrying in %.1fs (attempt %d/%d)",
                        getattr(fn, "__name__", "call"), delay, attempt + 1, max_attempts,
                    )
                    time.sleep(delay)
                    continue
            raise


def fetch_parent_message(client: Any, channel_id: str, thread_ts: str) -> dict[str, Any] | None:
    if client is None:
        return None
    try:
        resp = _slack_call(
            client.conversations_replies,
            channel=channel_id, ts=thread_ts, limit=1, inclusive=True,
        )
    except Exception:
        log.exception("conversations_replies (parent) failed for %s/%s", channel_id, thread_ts)
        return None
    messages = resp.get("messages") or []
    return messages[0] if messages else None


def fetch_thread_replies(client: Any, channel_id: str, thread_ts: str) -> list[dict[str, Any]]:
    """Return chronological thread messages (including the parent at index 0)."""
    if client is None:
        return []
    messages: list[dict[str, Any]] = []
    cursor: str | None = None
    try:
        while True:
            kwargs: dict[str, Any] = {
                "channel": channel_id,
                "ts": thread_ts,
                "limit": 100,
                "inclusive": True,
            }
            if cursor:
                kwargs["cursor"] = cursor
            resp = _slack_call(client.conversations_replies, **kwargs)
            messages.extend(resp.get("messages") or [])
            if not resp.get("has_more"):
                break
            cursor = (resp.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
    except Exception:
        log.exception("conversations_replies failed for %s/%s", channel_id, thread_ts)
        return []
    messages.sort(key=lambda m: _parse_ts(m.get("ts")) or 0.0)
    return messages


def list_bot_channels(client: Any) -> list[str]:
    """Return configured SLACK_CHANNEL_IDS, or all active public/private channels the bot is in."""
    if settings.SLACK_CHANNEL_IDS:
        return list(settings.SLACK_CHANNEL_IDS)
    if client is None:
        return []
    channels: list[str] = []
    cursor: str | None = None
    try:
        while True:
            kwargs: dict[str, Any] = {
                "types": "public_channel,private_channel",
                "exclude_archived": True,
                "limit": 200,
            }
            if cursor:
                kwargs["cursor"] = cursor
            resp = _slack_call(client.conversations_list, **kwargs)
            for ch in resp.get("channels") or []:
                cid = ch.get("id")
                if cid and ch.get("is_member"):
                    channels.append(str(cid))
            cursor = (resp.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
    except Exception:
        log.exception("conversations_list failed")
        return []
    return channels


def fetch_channel_history(
    client: Any,
    channel_id: str,
    oldest_ts: float,
) -> tuple[list[dict[str, Any]], bool]:
    """Return (chronological top-level messages newer than `oldest_ts`, success)."""
    if client is None:
        return [], False
    messages: list[dict[str, Any]] = []
    cursor: str | None = None
    try:
        while True:
            kwargs: dict[str, Any] = {
                "channel": channel_id,
                "oldest": f"{oldest_ts:.6f}",
                "inclusive": False,
                "limit": 200,
            }
            if cursor:
                kwargs["cursor"] = cursor
            resp = _slack_call(client.conversations_history, **kwargs)
            messages.extend(resp.get("messages") or [])
            if not resp.get("has_more"):
                break
            cursor = (resp.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
    except Exception:
        log.exception("conversations_history failed for %s", channel_id)
        return [], False
    messages.sort(key=lambda m: _parse_ts(m.get("ts")) or 0.0)
    return messages, True


def fetch_preceding_texts(
    client: Any,
    channel_id: str,
    before_ts: str | float,
    *,
    inclusive: bool = False,
    limit: int = _PRECEDING_CONTEXT_COUNT,
) -> list[str]:
    """Return up to `limit` top-level texts before `before_ts`. Empty on missing client or fetch failure."""
    if client is None:
        return []
    before = _parse_ts(before_ts)
    if before is None:
        return []
    try:
        resp = _slack_call(
            client.conversations_history,
            channel=channel_id,
            latest=f"{before:.6f}",
            inclusive=inclusive,
            limit=_PRECEDING_FETCH_LIMIT,
        )
    except Exception:
        log.exception("conversations_history (preceding) failed for %s", channel_id)
        return []
    return _preceding_texts(resp.get("messages") or [], before, inclusive=inclusive, limit=limit)


def _replies_without_parent(messages: list[dict[str, Any]], parent_ts: str) -> list[dict[str, Any]]:
    return [
        m
        for m in messages
        if m.get("ts") != parent_ts and _is_valid_user_message(m)
    ]


# ── Core event handling ──────────────────────────────────────────────────────

def _save_request(
    session: Session,
    channel_id: str,
    ts: str,
    requester_id: str,
    text: str,
    created_at: float,
) -> AccountRequest | None:
    req = AccountRequest(
        channel_id=channel_id,
        ts=ts,
        requester_id=requester_id,
        text=text,
        created_at=created_at,
    )
    session.add(req)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        return None
    return req


def _handle_top_level(
    session: Session,
    client: Any,
    channel_id: str,
    ts: str,
    ts_float: float,
    user_id: str,
    text: str,
    subtype: str | None,
) -> str:
    if user_id in settings.SLACK_WORKER_IDS:
        return "ignored"

    existing = session.get(AccountRequest, (channel_id, ts))
    if existing is not None:
        if subtype == "message_changed" and existing.resolved_at is None and existing.text != text:
            existing.text = text
            session.commit()
            return "updated"
        return "already_exists"

    preceding = fetch_preceding_texts(client, channel_id, ts)
    if not is_request(text, preceding):
        return "not_request"

    created = _save_request(session, channel_id, ts, user_id, text, ts_float)
    return "saved" if created is not None else "already_exists"


def _backfill_parent(
    session: Session,
    client: Any,
    channel_id: str,
    thread_ts: str,
) -> AccountRequest | None:
    parent = fetch_parent_message(client, channel_id, thread_ts)
    if not parent or not _is_valid_user_message(parent):
        return None
    parent_user = str(parent.get("user"))
    if parent_user in settings.SLACK_WORKER_IDS:
        return None
    parent_ts_float = _parse_ts(parent.get("ts") or thread_ts)
    if parent_ts_float is None:
        return None
    cutoff = time.time() - settings.SLACK_BACKFILL_DAYS * 86400
    if parent_ts_float < cutoff:
        return None
    parent_text = (parent.get("text") or "").strip()
    preceding = fetch_preceding_texts(client, channel_id, thread_ts)
    if not is_request(parent_text, preceding):
        return None

    created = _save_request(session, channel_id, thread_ts, parent_user, parent_text, parent_ts_float)
    return created or session.get(AccountRequest, (channel_id, thread_ts))


def handle_message(event: dict[str, Any], client: Any = None, db: Session | None = None) -> str:
    """Process a single Slack `message` event (top-level only). Returns a short outcome label."""
    if event.get("channel_type") in _IGNORED_CHANNEL_TYPES:
        return "ignored"

    subtype = event.get("subtype")
    if subtype not in _ALLOWED_SUBTYPES:
        return "ignored"

    msg = event.get("message") if subtype == "message_changed" else event
    if not isinstance(msg, dict):
        return "ignored"
    if msg.get("bot_id"):
        return "ignored"

    channel_id = event.get("channel")
    user_id = msg.get("user")
    ts = msg.get("ts")
    text = (msg.get("text") or "").strip()
    if not channel_id or not user_id or not ts or not text:
        return "ignored"

    ts_float = _parse_ts(ts)
    if ts_float is None:
        return "ignored"

    thread_ts = msg.get("thread_ts")
    is_thread_reply = bool(thread_ts and thread_ts != ts)
    if is_thread_reply:
        return "ignored"

    def apply(session: Session) -> str:
        return _handle_top_level(
            session, client, str(channel_id), str(ts), ts_float, str(user_id), text, subtype
        )

    return _with_db(db, apply)


def handle_reaction_added(event: dict[str, Any], client: Any = None, db: Session | None = None) -> str:
    """Resolve an open request when a worker adds a checkmark reaction (e.g. ✅)."""
    user_id = event.get("user")
    reaction = _normalize_reaction(event.get("reaction"))
    if reaction not in _resolution_reaction_set():
        return "ignored"

    if not user_id or user_id not in settings.SLACK_WORKER_IDS:
        log.info("slack reaction ignored (not worker): user=%s reaction=%s", user_id, reaction)
        return "ignored"

    item = event.get("item") or {}
    if item.get("type") != "message":
        return "ignored"

    channel_id = item.get("channel")
    ts = item.get("ts")
    if not channel_id or not ts:
        return "ignored"

    event_ts = _parse_ts(event.get("event_ts")) or time.time()

    def apply(session: Session) -> str:
        req = session.get(AccountRequest, (str(channel_id), str(ts)))
        if req is None:
            req = _backfill_parent(session, client, str(channel_id), str(ts))
            if req is None:
                log.info(
                    "slack reaction ignored (not a tracked request): channel=%s ts=%s user=%s",
                    channel_id, ts, user_id,
                )
                return "ignored"
        if req.resolved_at is not None:
            return "ignored"
        _mark_resolved(req, str(user_id), event_ts, "reaction")
        session.commit()
        log.info(
            "slack request resolved by reaction channel=%s ts=%s by=%s reaction=%s",
            channel_id, ts, user_id, reaction,
        )
        return "resolved"

    return _with_db(db, apply)


# ── Startup catch-up & retention ─────────────────────────────────────────────

def _request_window_cutoff(*, days: int | None = None, now: float | None = None) -> float:
    lookback_days = settings.SLACK_BACKFILL_DAYS if days is None else days
    return (time.time() if now is None else now) - lookback_days * 86400


def prune_old_requests(db: Session, retention_days: int | None = None, *, now: float | None = None) -> int:
    """Delete requests created before the backfill window. Returns deleted row count."""
    cutoff = _request_window_cutoff(days=retention_days, now=now)
    result = db.execute(
        delete(AccountRequest).where(AccountRequest.created_at < cutoff)
    )
    db.commit()
    return int(result.rowcount or 0)


def _evaluate_thread_replies(
    session: Session,
    client: Any,
    req: AccountRequest,
    *,
    parent_reactions: list[dict[str, Any]] | None = None,
) -> bool:
    """Inspect a request's parent reactions and thread replies for first response and resolution.

    Returns True if the request was newly marked resolved.
    """
    # 0. White check mark on the parent is enough; do not fetch replies or call the LLM.
    reactor_id = _parent_resolution_reactor(
        client, req.channel_id, req.ts, parent_reactions=parent_reactions
    )
    if reactor_id is not None:
        # Historical reactions have no timestamp from Slack; keep the request in its original period.
        _mark_resolved(req, reactor_id, req.created_at, "reaction")
        session.commit()
        log.info(
            "slack catch-up resolved channel=%s ts=%s by=%s via=reaction",
            req.channel_id, req.ts, reactor_id,
        )
        return True

    raw_thread = fetch_thread_replies(client, req.channel_id, req.ts)
    if not raw_thread:
        log.warning("slack catch-up got empty thread for %s/%s", req.channel_id, req.ts)
        return False
    replies = _replies_without_parent(raw_thread, req.ts)
    worker_replies = [
        m for m in replies if m.get("user") in settings.SLACK_WORKER_IDS
    ]

    if not worker_replies:
        if req.open_reason != _NO_WORKER_REASON:
            req.open_reason = _NO_WORKER_REASON
            session.commit()
        return False

    changed = False
    earliest = worker_replies[0]
    earliest_ts = _parse_ts(earliest.get("ts"))
    if req.first_response_at is None and earliest_ts is not None:
        req.first_response_at = earliest_ts
        req.handler_id = str(earliest.get("user"))
        changed = True

    latest_reply_ts = max((_parse_ts(m.get("ts")) or 0.0) for m in replies)
    prev_checked = req.last_checked_reply_ts
    if prev_checked is not None and latest_reply_ts <= prev_checked:
        if changed:
            session.commit()
        return False

    replies_to_check = [
        m
        for m in replies
        if prev_checked is None or (_parse_ts(m.get("ts")) or 0.0) > prev_checked
    ]
    worker_replies_to_check = [
        m for m in replies_to_check if m.get("user") in settings.SLACK_WORKER_IDS
    ]
    if not replies_to_check:
        if changed:
            session.commit()
        return False

    # 1. Check resolution phrases across unseen worker replies (cheap, no LLM).
    resolved_msg: dict[str, Any] | None = None
    method: str | None = None
    handler_id: str | None = None
    open_reason: str | None = None
    llm_failed = False
    if settings.SLACK_RESOLUTION_PHRASES:
        for m in worker_replies_to_check:
            if _matches_phrase(m.get("text") or "", settings.SLACK_RESOLUTION_PHRASES):
                resolved_msg = m
                handler_id = str(m.get("user"))
                method = "phrase"
                break

    # 2. Fallback: ask LLM once with the full thread, including requester follow-ups.
    if method is None:
        latest_reply = replies_to_check[-1]
        latest_is_worker = latest_reply.get("user") in settings.SLACK_WORKER_IDS
        check = is_resolved(
            req.text,
            replies=replies,
            latest_reply_text=(latest_reply.get("text") or "").strip(),
            check_phrases=latest_is_worker,
            client=client,
            requester_id=req.requester_id,
        )
        method = check.method
        open_reason = check.reason
        llm_failed = check.failed
        if check.cancelled:
            _delete_cancelled_request(session, req, via="llm")
            return False
        if method is not None:
            resolved_msg = latest_reply
            handler_id = (
                str(latest_reply.get("user"))
                if latest_is_worker
                else str(worker_replies[-1].get("user"))
            )

    newly_resolved = False
    if method is not None and resolved_msg is not None and handler_id is not None:
        resolved_ts = _parse_ts(resolved_msg.get("ts"))
        if resolved_ts is not None:
            req.resolved_at = resolved_ts
            req.handler_id = handler_id
            req.resolved_by = method
            req.open_reason = None
            req.last_checked_reply_ts = latest_reply_ts
            changed = True
            newly_resolved = True
            log.info(
                "slack catch-up resolved channel=%s ts=%s by=%s via=%s",
                req.channel_id, req.ts, req.handler_id, method,
            )
    else:
        if not llm_failed and latest_reply_ts > 0 and req.last_checked_reply_ts != latest_reply_ts:
            req.last_checked_reply_ts = latest_reply_ts
            changed = True
        if open_reason and req.open_reason != open_reason:
            req.open_reason = open_reason
            changed = True

    if changed:
        session.commit()
    return newly_resolved


def backfill_recent_history(
    client: Any,
    db: Session | None = None,
    *,
    days: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Scan channel histories for requests missed in the last `days` days.

    Uses per-channel `SlackChannelSync.last_scanned_ts` so subsequent launches
    only examine new messages instead of re-calling the LLM on old non-requests.
    """
    lookback_days = settings.SLACK_BACKFILL_DAYS if days is None else days
    summary: dict[str, Any] = {
        "channels": 0,
        "saved": 0,
        "resolved": 0,
        "checked_keys": set(),
    }
    if client is None or lookback_days <= 0:
        return summary

    cutoff_ts = (time.time() if now is None else now) - lookback_days * 86400
    channels = list_bot_channels(client)
    summary["channels"] = len(channels)

    def apply(session: Session) -> dict[str, Any]:
        prune_old_requests(session, retention_days=lookback_days, now=now)
        for channel_id in channels:
            sync = session.get(SlackChannelSync, channel_id)
            oldest_ts = max(cutoff_ts, sync.last_scanned_ts) if sync is not None else cutoff_ts
            messages, ok = fetch_channel_history(client, channel_id, oldest_ts)
            if not ok:
                continue

            # Include the watermark message itself so the first new candidate still has context.
            recent_texts = fetch_preceding_texts(
                client, channel_id, oldest_ts, inclusive=True
            )

            new_watermark: float | None = None
            halted_on_error = False

            for msg in messages:
                ts_raw = msg.get("ts")
                ts_float = _parse_ts(ts_raw)
                if ts_float is None:
                    continue

                context_text = _context_message_text(msg)

                # Advance past non-candidate messages (thread replies, bots, joins, workers).
                thread_ts = msg.get("thread_ts")
                is_reply = bool(thread_ts and thread_ts != ts_raw)
                if is_reply or not _is_valid_user_message(msg) or msg.get("user") in settings.SLACK_WORKER_IDS:
                    if context_text:
                        recent_texts = (recent_texts + [context_text])[-_PRECEDING_CONTEXT_COUNT:]
                    if not halted_on_error:
                        new_watermark = ts_float
                    continue

                ts = str(ts_raw)
                existing = session.get(AccountRequest, (channel_id, ts))
                if existing is not None:
                    if context_text:
                        recent_texts = (recent_texts + [context_text])[-_PRECEDING_CONTEXT_COUNT:]
                    if not halted_on_error:
                        new_watermark = ts_float
                    continue

                text = (msg.get("text") or "").strip()
                verdict = _classify_request(text, recent_texts)
                if context_text:
                    recent_texts = (recent_texts + [context_text])[-_PRECEDING_CONTEXT_COUNT:]
                if verdict is None:
                    # Transient LLM failure: do not advance watermark past this message.
                    halted_on_error = True
                    continue

                if verdict:
                    req = _save_request(session, channel_id, ts, str(msg.get("user")), text, ts_float)
                    if req is not None:
                        summary["saved"] += 1
                        reactions = msg.get("reactions")
                        reactor_id = _find_worker_resolution_reaction(reactions)
                        has_replies = bool((msg.get("reply_count") or 0) > 0 or msg.get("latest_reply"))
                        if reactor_id is not None:
                            summary["checked_keys"].add((channel_id, ts))
                            _mark_resolved(req, reactor_id, ts_float, "reaction")
                            session.commit()
                            summary["resolved"] += 1
                        elif has_replies:
                            summary["checked_keys"].add((channel_id, ts))
                            if _evaluate_thread_replies(session, client, req, parent_reactions=reactions):
                                summary["resolved"] += 1

                if not halted_on_error:
                    new_watermark = ts_float

            if new_watermark is not None:
                if sync is None:
                    session.add(SlackChannelSync(channel_id=channel_id, last_scanned_ts=new_watermark))
                elif new_watermark > sync.last_scanned_ts:
                    sync.last_scanned_ts = new_watermark
                session.commit()

        return summary

    return _with_db(db, apply)


def resolve_open_requests_by_reaction(
    client: Any,
    db: Session | None = None,
    *,
    now: float | None = None,
) -> int:
    """Resolve in-window open requests that already have a worker check mark. No thread/LLM work."""
    if client is None:
        return 0
    cutoff = _request_window_cutoff(now=now)

    def apply(session: Session) -> int:
        open_reqs = list(
            session.scalars(
                select(AccountRequest)
                .where(
                    AccountRequest.resolved_at.is_(None),
                    AccountRequest.created_at >= cutoff,
                )
                .order_by(AccountRequest.created_at)
            )
        )
        resolved_count = 0
        for req in open_reqs:
            reactor_id = _parent_resolution_reactor(client, req.channel_id, req.ts)
            if reactor_id is None:
                continue
            _mark_resolved(req, reactor_id, req.created_at, "reaction")
            session.commit()
            resolved_count += 1
            log.info(
                "slack reaction catch-up resolved channel=%s ts=%s by=%s via=reaction",
                req.channel_id, req.ts, reactor_id,
            )
        log.info(
            "slack reaction catch-up checked=%d resolved=%d",
            len(open_reqs), resolved_count,
        )
        return resolved_count

    return _with_db(db, apply)


def catch_up_open_requests(
    client: Any,
    db: Session | None = None,
    *,
    skip_keys: set[tuple[str, str]] | None = None,
    min_age_seconds: float | None = None,
    now: float | None = None,
) -> int:
    """Inspect open requests for resolution reactions and new thread replies. Returns count newly resolved."""
    if client is None:
        return 0
    skipped = skip_keys or set()
    max_created_at: float | None = None
    if min_age_seconds is not None:
        max_created_at = (time.time() if now is None else now) - min_age_seconds

    def apply(session: Session) -> int:
        stmt = select(AccountRequest).where(AccountRequest.resolved_at.is_(None))
        if max_created_at is not None:
            stmt = stmt.where(AccountRequest.created_at <= max_created_at)
        stmt = stmt.order_by(AccountRequest.created_at)
        open_reqs = list(session.scalars(stmt))
        checked_count = 0
        resolved_count = 0
        for req in open_reqs:
            if (req.channel_id, req.ts) in skipped:
                continue
            checked_count += 1
            if _evaluate_thread_replies(session, client, req):
                resolved_count += 1
        log.info("slack catch-up checked=%d resolved=%d", checked_count, resolved_count)
        return resolved_count

    return _with_db(db, apply)


# ── Stats & query helpers (for KPI web UI) ───────────────────────────────────

def list_requests(
    db: Session,
    *,
    open_only: bool = False,
    channel_id: str | None = None,
    limit: int = 100,
) -> list[AccountRequest]:
    stmt = select(AccountRequest)
    if open_only:
        stmt = stmt.where(AccountRequest.resolved_at.is_(None))
    if channel_id:
        stmt = stmt.where(AccountRequest.channel_id == channel_id)
    stmt = stmt.order_by(AccountRequest.created_at.desc()).limit(limit)
    return list(db.scalars(stmt))


def _avg(values: list[float]) -> float | None:
    return (sum(values) / len(values)) if values else None


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _resolution_seconds(req: AccountRequest) -> float | None:
    """Return measured resolution duration, excluding backfilled reactions without a real timestamp."""
    if req.resolved_at is None:
        return None
    if req.resolved_by == "reaction" and req.resolved_at <= req.created_at:
        return None
    return max(0.0, req.resolved_at - req.created_at)


def get_request_stats(
    db: Session,
    *,
    start_ts: float,
    end_ts: float,
    channel_id: str | None = None,
) -> dict[str, Any]:
    """Compute request counts and wall-clock response/resolution metrics for [start_ts, end_ts).

    - `created_count` and `avg_first_response_seconds` are based on requests created in the window.
    - `resolved_count`, resolution time metrics, and `by_handler` are based on requests resolved in the window.
    - `open_count` reflects currently unresolved requests (optionally scoped to `channel_id`).
    """
    created_stmt = select(AccountRequest).where(
        AccountRequest.created_at >= start_ts,
        AccountRequest.created_at < end_ts,
    )
    resolved_stmt = select(AccountRequest).where(
        AccountRequest.resolved_at.is_not(None),
        AccountRequest.resolved_at >= start_ts,
        AccountRequest.resolved_at < end_ts,
    )
    open_stmt = select(AccountRequest).where(AccountRequest.resolved_at.is_(None))

    if channel_id:
        created_stmt = created_stmt.where(AccountRequest.channel_id == channel_id)
        resolved_stmt = resolved_stmt.where(AccountRequest.channel_id == channel_id)
        open_stmt = open_stmt.where(AccountRequest.channel_id == channel_id)

    created_rows = list(db.scalars(created_stmt))
    resolved_rows = list(db.scalars(resolved_stmt))
    open_rows = list(db.scalars(open_stmt))

    resolution_durations = [
        dur for r in resolved_rows if (dur := _resolution_seconds(r)) is not None
    ]
    first_response_durations = [
        max(0.0, r.first_response_at - r.created_at)
        for r in created_rows
        if r.first_response_at is not None
    ]

    handler_counts: dict[str, int] = defaultdict(int)
    handler_durations: dict[str, list[float]] = defaultdict(list)
    for r in resolved_rows:
        if r.handler_id and r.resolved_at is not None:
            handler_counts[r.handler_id] += 1
            dur = _resolution_seconds(r)
            if dur is not None:
                handler_durations[r.handler_id].append(dur)

    by_handler = [
        {
            "handler_id": hid,
            "resolved_count": count,
            "avg_resolution_seconds": _avg(handler_durations.get(hid, [])),
            "median_resolution_seconds": _median(handler_durations.get(hid, [])),
        }
        for hid, count in handler_counts.items()
    ]
    by_handler.sort(key=lambda item: (-item["resolved_count"], item["handler_id"]))

    channel_counts: dict[str, dict[str, int]] = defaultdict(
        lambda: {"created_count": 0, "resolved_count": 0, "open_count": 0}
    )
    for r in created_rows:
        channel_counts[r.channel_id]["created_count"] += 1
    for r in resolved_rows:
        channel_counts[r.channel_id]["resolved_count"] += 1
    for r in open_rows:
        channel_counts[r.channel_id]["open_count"] += 1

    by_channel = [
        {"channel_id": cid, **counts}
        for cid, counts in sorted(channel_counts.items())
    ]

    return {
        "start_ts": start_ts,
        "end_ts": end_ts,
        "created_count": len(created_rows),
        "resolved_count": len(resolved_rows),
        "open_count": len(open_rows),
        "avg_resolution_seconds": _avg(resolution_durations),
        "median_resolution_seconds": _median(resolution_durations),
        "avg_first_response_seconds": _avg(first_response_durations),
        "by_handler": by_handler,
        "by_channel": by_channel,
    }


def stats_for_period(
    db: Session,
    period: Literal["day", "week", "month"],
    *,
    channel_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute request stats from the start of the current day/week/month (Europe/Moscow) to `now`."""
    current = now or utcnow()
    zone = tz(settings.TIMEZONE)
    today = local_date(current, settings.TIMEZONE)

    if period == "day":
        start_day = today
    elif period == "week":
        start_day = today - timedelta(days=today.weekday())
    elif period == "month":
        start_day = today.replace(day=1)
    else:
        raise ValueError(f"Unsupported period: {period!r}")

    start_dt = datetime(start_day.year, start_day.month, start_day.day, tzinfo=zone)
    return get_request_stats(
        db,
        start_ts=start_dt.timestamp(),
        end_ts=current.timestamp(),
        channel_id=channel_id,
    )


# ── Cached Slack display names & UI view-model ───────────────────────────────

_NAMES_TTL = 3600.0
_names_lock = threading.Lock()
_channel_names_cache: dict[str, str] = {}
_channel_names_expires = 0.0
_user_names_cache: dict[str, str] = {}
_user_names_expires: dict[str, float] = {}
_users_scope_blocked_until = 0.0
_web_client: Any = None

_WEEKDAYS_SHORT = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def _default_web_client() -> Any:
    global _web_client
    if not settings.SLACK_BOT_TOKEN:
        return None
    if _web_client is None:
        from slack_sdk import WebClient
        _web_client = WebClient(token=settings.SLACK_BOT_TOKEN)
    return _web_client


def _is_missing_scope(exc: Exception) -> bool:
    resp = getattr(exc, "response", None)
    if resp is None:
        return False
    getter = getattr(resp, "get", None)
    return callable(getter) and getter("error") == "missing_scope"


def resolve_channel_names(client: Any = None, *, now: float | None = None) -> dict[str, str]:
    """Return cached `{channel_id: '#name'}` from Slack `conversations_list`."""
    global _channel_names_cache, _channel_names_expires
    ts_now = time.time() if now is None else now
    with _names_lock:
        if _channel_names_cache and ts_now < _channel_names_expires:
            return dict(_channel_names_cache)
        if ts_now < _channel_names_expires:
            return {}

    api = client if client is not None else _default_web_client()
    if api is None:
        return dict(_channel_names_cache)

    names: dict[str, str] = {}
    cursor: str | None = None
    try:
        while True:
            kwargs: dict[str, Any] = {
                "types": "public_channel,private_channel",
                "exclude_archived": True,
                "limit": 200,
            }
            if cursor:
                kwargs["cursor"] = cursor
            resp = api.conversations_list(**kwargs)
            for ch in resp.get("channels") or []:
                cid = ch.get("id")
                name = (ch.get("name") or "").strip()
                if cid and name:
                    names[str(cid)] = f"#{name}"
            cursor = (resp.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
    except Exception as exc:
        if _is_missing_scope(exc):
            log.info("slack channel name lookup skipped (missing scope)")
        else:
            log.warning("slack channel name lookup failed: %s", exc)
        with _names_lock:
            _channel_names_expires = ts_now + _NAMES_TTL
        return dict(_channel_names_cache)

    with _names_lock:
        _channel_names_cache = names
        _channel_names_expires = ts_now + _NAMES_TTL
    return dict(names)


def resolve_user_names(
    user_ids: Iterable[str],
    client: Any = None,
    *,
    now: float | None = None,
) -> dict[str, str]:
    """Return cached `{user_id: display_name}` via Slack `users.info` (falls back to raw ID)."""
    global _users_scope_blocked_until
    unique = {str(uid) for uid in user_ids if uid}
    if not unique:
        return {}

    ts_now = time.time() if now is None else now
    api = client if client is not None else _default_web_client()

    result: dict[str, str] = {}
    missing: list[str] = []
    with _names_lock:
        blocked = ts_now < _users_scope_blocked_until
        for uid in unique:
            cached = _user_names_cache.get(uid)
            exp = _user_names_expires.get(uid, 0.0)
            if cached and ts_now < exp:
                result[uid] = cached
            elif not blocked and api is not None and ts_now >= exp:
                missing.append(uid)

    if api is not None and missing:
        for uid in missing:
            try:
                resp = api.users_info(user=uid)
                user_obj = resp.get("user") or {}
                profile = user_obj.get("profile") or {}
                label = (
                    (profile.get("display_name") or "").strip()
                    or (profile.get("real_name") or "").strip()
                    or (user_obj.get("real_name") or "").strip()
                    or (user_obj.get("name") or "").strip()
                )
                with _names_lock:
                    if label:
                        _user_names_cache[uid] = label
                        result[uid] = label
                    _user_names_expires[uid] = ts_now + _NAMES_TTL
            except Exception as exc:
                if _is_missing_scope(exc):
                    log.info("slack user name lookup skipped (add users:read bot scope for display names)")
                    with _names_lock:
                        _users_scope_blocked_until = ts_now + _NAMES_TTL
                    break
                log.warning("slack users.info failed for %s: %s", uid, exc)
                with _names_lock:
                    _user_names_expires[uid] = ts_now + _NAMES_TTL

    return {uid: result.get(uid, uid) for uid in unique}


def _bar_path(x: float, y: float, w: float, h: float, r: float = 4.0) -> str:
    """SVG path for a vertical column with rounded top corners and square baseline."""
    if h <= 0 or w <= 0:
        return ""
    rr = min(r, w / 2.0, h)
    x2 = x + w
    y2 = y + h
    return (
        f"M {x:.1f} {y2:.1f} "
        f"L {x:.1f} {y + rr:.1f} "
        f"Q {x:.1f} {y:.1f} {x + rr:.1f} {y:.1f} "
        f"L {x2 - rr:.1f} {y:.1f} "
        f"Q {x2:.1f} {y:.1f} {x2:.1f} {y + rr:.1f} "
        f"L {x2:.1f} {y2:.1f} Z"
    )


def _nice_ceiling(max_val: float, steps: int = 4) -> tuple[float, float]:
    """Return (axis_max, step) rounded to clean ticks."""
    if max_val <= 0:
        return float(steps), 1.0
    raw = max_val / steps
    mag = 10 ** math.floor(math.log10(raw))
    frac = raw / mag
    if frac <= 1:
        nice_step = 1 * mag
    elif frac <= 2:
        nice_step = 2 * mag
    elif frac <= 5:
        nice_step = 5 * mag
    else:
        nice_step = 10 * mag
    return nice_step * steps, nice_step


def _chart_axis(max_val: float, *, unit: str = "", as_hours: bool = False) -> tuple[float, list[dict[str, Any]]]:
    axis_max, step = _nice_ceiling(max_val, steps=4)
    plot_top, plot_bottom = 20.0, 186.0
    plot_h = plot_bottom - plot_top
    ticks: list[dict[str, Any]] = []
    for i in range(5):
        val = step * i
        y = plot_bottom - (val / axis_max) * plot_h if axis_max else plot_bottom
        if as_hours:
            hrs = val / 3600.0
            label = "0" if val == 0 else (f"{int(round(hrs))} ч" if abs(hrs - round(hrs)) < 0.05 else f"{hrs:.1f} ч")
        elif unit == "min":
            mins = val / 60.0
            label = "0" if val == 0 else f"{int(round(mins))} м"
        else:
            label = str(int(round(val)))
        ticks.append({"val": val, "y": round(y, 1), "label": label})
    return axis_max, ticks


def _days_ru(n: int) -> str:
    rem100 = abs(n) % 100
    rem10 = abs(n) % 10
    if 11 <= rem100 <= 14:
        return f"{n} дней"
    if rem10 == 1:
        return f"{n} день"
    if 2 <= rem10 <= 4:
        return f"{n} дня"
    return f"{n} дней"


def _build_column_chart(
    buckets: list[dict[str, Any]],
    value_key: str,
    *,
    kind: Literal["count", "duration"],
    ref_line_val: float | None = None,
) -> dict[str, Any]:
    """Compute SVG coordinates for a single-axis column chart (bar width capped at 24px)."""
    svg_w, svg_h = 720.0, 220.0
    left, right, top, bottom = 52.0, 706.0, 20.0, 186.0
    plot_w = right - left
    plot_h = bottom - top

    raw_vals = [float(b[value_key] or 0.0) for b in buckets]
    max_raw = max(raw_vals, default=0.0)
    if ref_line_val is not None:
        max_raw = max(max_raw, float(ref_line_val))

    if kind == "duration":
        as_hours = max_raw >= 3 * 3600
        unit = "" if as_hours else "min"
        # Ensure minimum 60m ceiling on durations so tiny values look proportional
        axis_max, ticks = _chart_axis(max(max_raw, 60.0 if max_raw > 0 else 3600.0), unit=unit, as_hours=as_hours)
    else:
        axis_max, ticks = _chart_axis(max(max_raw, 4.0), unit="")

    n = max(1, len(buckets))
    slot_w = plot_w / n
    bar_w = min(24.0, max(4.0, slot_w * 0.62))
    label_every = 1 if n <= 12 else (2 if n <= 24 else 5)

    peak_idx = -1
    peak_val = 0.0
    if any(v > 0 for v in raw_vals):
        for idx, v in enumerate(raw_vals):
            if v > peak_val:
                peak_val = v
                peak_idx = idx

    bars: list[dict[str, Any]] = []
    for idx, b in enumerate(buckets):
        val = raw_vals[idx]
        cx = left + slot_w * (idx + 0.5)
        bx = cx - bar_w / 2.0
        bh = (val / axis_max) * plot_h if (axis_max > 0 and val > 0) else 0.0
        if 0 < bh < 2.0:
            bh = 2.0
        by = bottom - bh
        show_x = (idx % label_every == 0) or (idx == n - 1 and (idx % label_every) >= label_every // 2 + 1)
        bars.append({
            **b,
            "val": val,
            "x": round(bx, 1),
            "y": round(by, 1),
            "w": round(bar_w, 1),
            "h": round(bh, 1),
            "cx": round(cx, 1),
            "hit_x": round(left + slot_w * idx, 1),
            "hit_w": round(slot_w, 1),
            "path": _bar_path(bx, by, bar_w, bh, r=4.0),
            "show_x": show_x,
            "show_peak": idx == peak_idx and val > 0,
        })

    ref_y: float | None = None
    if ref_line_val is not None and ref_line_val > 0 and axis_max > 0:
        ref_y = round(bottom - (ref_line_val / axis_max) * plot_h, 1)

    return {
        "svg_w": int(svg_w),
        "svg_h": int(svg_h),
        "left": left,
        "right": right,
        "top": top,
        "bottom": bottom,
        "ticks": ticks,
        "bars": bars,
        "has_data": any(v > 0 for v in raw_vals),
        "ref_y": ref_y,
        "ref_val": ref_line_val,
    }


def _parse_iso_date(raw: str | None) -> date | None:
    value = (raw or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _range_label(start_day: date, end_inclusive: date) -> str:
    if start_day == end_inclusive:
        return f"{start_day:%d.%m.%Y}"
    month = start_day.strftime("%Y-%m")
    if start_day.day == 1 and end_inclusive == last_date(month) and start_day.month == end_inclusive.month:
        return f"{month_name(month)} {month[:4]}"
    if start_day.year == end_inclusive.year:
        return f"{start_day:%d.%m} — {end_inclusive:%d.%m.%Y}"
    return f"{start_day:%d.%m.%Y} — {end_inclusive:%d.%m.%Y}"


def _shift_range(start_day: date, end_inclusive: date, direction: int) -> tuple[date, date]:
    month = start_day.strftime("%Y-%m")
    if start_day.day == 1 and end_inclusive == last_date(month) and start_day.month == end_inclusive.month:
        shifted = shift_month(month, direction)
        return first_date(shifted), last_date(shifted)
    span = (end_inclusive - start_day).days + 1
    delta = timedelta(days=span * direction)
    return start_day + delta, end_inclusive + delta


def _bounds_payload(
    period: str,
    start_day: date,
    end_day: date,
    input_value: str,
    input_type: str,
) -> dict[str, Any]:
    end_inclusive = end_day - timedelta(days=1)
    prev_from, prev_to = _shift_range(start_day, end_inclusive, -1)
    next_from, next_to = _shift_range(start_day, end_inclusive, 1)
    n_days = (end_day - start_day).days
    if n_days <= 1:
        bucket_unit = "hour"
    elif n_days <= 45:
        bucket_unit = "day"
    else:
        bucket_unit = "week"
    return {
        "period": period,
        "start_day": start_day,
        "end_day": end_day,
        "date_from": start_day.isoformat(),
        "date_to": end_inclusive.isoformat(),
        "input_value": input_value,
        "input_type": input_type,
        "prev_ref": prev_from.isoformat(),
        "next_ref": next_from.isoformat(),
        "prev_from": prev_from.isoformat(),
        "prev_to": prev_to.isoformat(),
        "next_from": next_from.isoformat(),
        "next_to": next_to.isoformat(),
        "range_label": _range_label(start_day, end_inclusive),
        "bucket_unit": bucket_unit,
    }


def _parse_period_bounds(
    period: str,
    ref_date: str | None,
    month_hint: str | None,
    now: datetime,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Resolve a day/week/month/custom range into inclusive dates and chart metadata."""
    zone_name = settings.TIMEZONE
    today = local_date(now, zone_name)
    start = _parse_iso_date(date_from)
    end = _parse_iso_date(date_to)
    if start or end:
        start = start or end
        end = end or start
        assert start is not None and end is not None
        if start > end:
            start, end = end, start
        return _bounds_payload("range", start, end + timedelta(days=1), start.isoformat(), "date")

    norm_period = period if period in ("day", "week", "month") else "month"
    raw_ref = (ref_date or "").strip()

    if norm_period == "month":
        m = ""
        if re.match(r"^\d{4}-(0[1-9]|1[0-2])", raw_ref):
            m = raw_ref[:7]
        elif month_hint and re.match(r"^\d{4}-(0[1-9]|1[0-2])$", month_hint):
            m = month_hint
        else:
            m = today.strftime("%Y-%m")
        start_day = first_date(m)
        end_day = last_date(m) + timedelta(days=1)
        return _bounds_payload(norm_period, start_day, end_day, m, "month")

    anchor = today
    parsed_ref = _parse_iso_date(raw_ref)
    if parsed_ref is not None:
        anchor = parsed_ref
    elif re.match(r"^\d{4}-(0[1-9]|1[0-2])$", raw_ref):
        anchor = first_date(raw_ref)

    if norm_period == "week":
        start_day = anchor - timedelta(days=anchor.weekday())
        end_day = start_day + timedelta(days=7)
        return _bounds_payload(norm_period, start_day, end_day, start_day.isoformat(), "date")

    start_day = anchor
    end_day = anchor + timedelta(days=1)
    return _bounds_payload(norm_period, start_day, end_day, start_day.isoformat(), "date")


def month_picker_state(month: str, requests_view: dict[str, Any] | None = None) -> dict[str, str]:
    """Header picker values: request range when present, otherwise the KPI month."""
    if requests_view:
        return {
            "date_from": requests_view["date_from"],
            "date_to": requests_view["date_to"],
            "range_label": requests_view["range_label"],
            "prev_from": requests_view["prev_from"],
            "prev_to": requests_view["prev_to"],
            "next_from": requests_view["next_from"],
            "next_to": requests_view["next_to"],
        }
    start_day = first_date(month)
    end_inclusive = last_date(month)
    payload = _bounds_payload("month", start_day, end_inclusive + timedelta(days=1), month, "month")
    return {
        "date_from": payload["date_from"],
        "date_to": payload["date_to"],
        "range_label": payload["range_label"],
        "prev_from": payload["prev_from"],
        "prev_to": payload["prev_to"],
        "next_from": payload["next_from"],
        "next_to": payload["next_to"],
    }


def _month_bounds_ts(month: str) -> tuple[float, float]:
    zone = tz(settings.TIMEZONE)
    start_d = first_date(month)
    end_d = last_date(month) + timedelta(days=1)
    start_ts = datetime(start_d.year, start_d.month, start_d.day, tzinfo=zone).timestamp()
    end_ts = datetime(end_d.year, end_d.month, end_d.day, tzinfo=zone).timestamp()
    return start_ts, end_ts


def month_requests_summary(db: Session, month: str) -> dict[str, Any]:
    """Compact request counts & avg resolution time for a YYYY-MM month (for /dashboard)."""
    start_ts, end_ts = _month_bounds_ts(month)
    stats = get_request_stats(db, start_ts=start_ts, end_ts=end_ts)
    return {
        "month": month,
        "created_count": stats["created_count"],
        "resolved_count": stats["resolved_count"],
        "open_count": stats["open_count"],
        "avg_resolution_seconds": stats["avg_resolution_seconds"],
    }


def month_fulfilment_card(db: Session, month: str) -> dict[str, Any]:
    """Metric tile: share of requests created in `month` that are now resolved."""
    start_ts, end_ts = _month_bounds_ts(month)
    created_rows = list(
        db.scalars(
            select(AccountRequest).where(
                AccountRequest.created_at >= start_ts,
                AccountRequest.created_at < end_ts,
            )
        )
    )
    fulfilled = sum(1 for r in created_rows if r.resolved_at is not None)
    value = None if not created_rows else round(100.0 * fulfilled / len(created_rows), 1)
    target = 100.0
    status, label_text, hint, pct = "idle", "Нет данных", "", None
    if value is not None:
        ok = value >= target
        status, label_text = ("good", "В норме") if ok else ("bad", "Вне норматива")
        pct = min(100.0, value)
        hint = f"Решено {fulfilled} из {len(created_rows)} заявок за месяц."
    else:
        hint = "Нет заявок за выбранный месяц."
    return {
        "key": "requests_fulfilment",
        "label": "Выполнение заявок баинга",
        "unit": "%",
        "value": value,
        "target": target,
        "direction": "higher",
        "status": status,
        "label_text": label_text,
        "hint": hint,
        "pct": pct,
        "weight": 0,
        "derived": True,
    }


def build_requests_view(
    db: Session,
    *,
    period: str = "month",
    ref_date: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    channel_id: str = "",
    handler_id: str = "",
    month_hint: str | None = None,
    now: datetime | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """Build complete filterable view-model for `_sec_requests.html` (no % fulfilled metric)."""
    current = now or utcnow()
    zone = tz(settings.TIMEZONE)
    today = local_date(current, settings.TIMEZONE)
    week_from = today - timedelta(days=today.weekday())
    week_to = week_from + timedelta(days=6)
    month_from = today.replace(day=1)
    month_to = last_date(today.strftime("%Y-%m"))
    bounds = _parse_period_bounds(
        period, ref_date, month_hint, current, date_from=date_from, date_to=date_to,
    )
    norm_period = bounds["period"]
    start_day = bounds["start_day"]
    end_day = bounds["end_day"]
    input_value = bounds["input_value"]
    prev_ref = bounds["prev_ref"]
    next_ref = bounds["next_ref"]
    range_label = bounds["range_label"]
    input_type = bounds["input_type"]
    bucket_unit = bounds["bucket_unit"]
    start_dt = datetime(start_day.year, start_day.month, start_day.day, tzinfo=zone)
    end_dt = datetime(end_day.year, end_day.month, end_day.day, tzinfo=zone)
    start_ts = start_dt.timestamp()
    end_ts = end_dt.timestamp()

    sel_channel = (channel_id or "").strip()
    sel_handler = (handler_id or "").strip()

    # Collect filter dropdown options across all saved requests (never narrowed by current selection)
    all_channel_ids = set(db.scalars(select(AccountRequest.channel_id).distinct()))
    all_handler_ids = set(settings.SLACK_WORKER_IDS) | {
        h for h in db.scalars(select(AccountRequest.handler_id).distinct()) if h
    }

    created_stmt = select(AccountRequest).where(
        AccountRequest.created_at >= start_ts,
        AccountRequest.created_at < end_ts,
    )
    resolved_stmt = select(AccountRequest).where(
        AccountRequest.resolved_at.is_not(None),
        AccountRequest.resolved_at >= start_ts,
        AccountRequest.resolved_at < end_ts,
    )
    open_stmt = select(AccountRequest).where(AccountRequest.resolved_at.is_(None))
    recent_stmt = select(AccountRequest).where(
        (AccountRequest.created_at >= start_ts) & (AccountRequest.created_at < end_ts)
        | (
            AccountRequest.resolved_at.is_not(None)
            & (AccountRequest.resolved_at >= start_ts)
            & (AccountRequest.resolved_at < end_ts)
        )
    )

    if sel_channel:
        created_stmt = created_stmt.where(AccountRequest.channel_id == sel_channel)
        resolved_stmt = resolved_stmt.where(AccountRequest.channel_id == sel_channel)
        open_stmt = open_stmt.where(AccountRequest.channel_id == sel_channel)
        recent_stmt = recent_stmt.where(AccountRequest.channel_id == sel_channel)

    if sel_handler:
        created_stmt = created_stmt.where(AccountRequest.handler_id == sel_handler)
        resolved_stmt = resolved_stmt.where(AccountRequest.handler_id == sel_handler)
        open_stmt = open_stmt.where(AccountRequest.handler_id == sel_handler)
        recent_stmt = recent_stmt.where(AccountRequest.handler_id == sel_handler)

    created_rows = list(db.scalars(created_stmt))
    resolved_rows = list(db.scalars(resolved_stmt))
    open_rows = list(db.scalars(open_stmt.order_by(AccountRequest.created_at.asc())))
    recent_rows = list(db.scalars(recent_stmt.order_by(AccountRequest.created_at.desc()).limit(30)))

    user_ids_needed = set(all_handler_ids)
    for r in recent_rows:
        user_ids_needed.add(r.requester_id)
        if r.handler_id:
            user_ids_needed.add(r.handler_id)
    for r in open_rows[:50]:
        user_ids_needed.add(r.requester_id)
        if r.handler_id:
            user_ids_needed.add(r.handler_id)

    channel_names = resolve_channel_names(client=client)
    user_names = resolve_user_names(user_ids_needed, client=client)

    resolution_durations = [
        dur for r in resolved_rows if (dur := _resolution_seconds(r)) is not None
    ]
    first_response_durations = [
        max(0.0, r.first_response_at - r.created_at)
        for r in created_rows
        if r.first_response_at is not None
    ]

    stats = {
        "created_count": len(created_rows),
        "resolved_count": len(resolved_rows),
        "open_count": len(open_rows),
        "avg_resolution_seconds": _avg(resolution_durations),
        "median_resolution_seconds": _median(resolution_durations),
        "avg_first_response_seconds": _avg(first_response_durations),
    }

    # Build time buckets
    if bucket_unit == "hour":
        bucket_defs = [
            (h, f"{h:02d}", f"{start_day:%d.%m} {h:02d}:00–{h:02d}:59")
            for h in range(24)
        ]

        def bucket_key(ts_val: float) -> int:
            return datetime.fromtimestamp(ts_val, tz=zone).hour
    elif bucket_unit == "week":
        bucket_defs = []
        week_start = start_day - timedelta(days=start_day.weekday())
        last_day = end_day - timedelta(days=1)
        while week_start <= last_day:
            week_end = week_start + timedelta(days=6)
            bucket_defs.append((
                week_start.isoformat(),
                f"{week_start:%d.%m}",
                f"{week_start:%d.%m} — {week_end:%d.%m.%Y}",
            ))
            week_start += timedelta(days=7)

        def bucket_key(ts_val: float) -> str:
            day = datetime.fromtimestamp(ts_val, tz=zone).date()
            return (day - timedelta(days=day.weekday())).isoformat()
    else:
        n_days = (end_day - start_day).days
        bucket_defs = []
        for offset in range(n_days):
            d = start_day + timedelta(days=offset)
            label = _WEEKDAYS_SHORT[d.weekday()] if n_days <= 7 else str(d.day)
            full_label = (
                f"{_WEEKDAYS_SHORT[d.weekday()]}, {d:%d.%m}" if n_days <= 7 else f"{d:%d.%m.%Y}"
            )
            bucket_defs.append((d.isoformat(), label, full_label))

        def bucket_key(ts_val: float) -> str:
            return datetime.fromtimestamp(ts_val, tz=zone).date().isoformat()

    created_by_bucket: dict[Any, int] = defaultdict(int)
    resolved_count_by_bucket: dict[Any, int] = defaultdict(int)
    resolved_by_bucket: dict[Any, list[float]] = defaultdict(list)
    for r in created_rows:
        created_by_bucket[bucket_key(r.created_at)] += 1
    for r in resolved_rows:
        if r.resolved_at is not None:
            bkey = bucket_key(r.resolved_at)
            resolved_count_by_bucket[bkey] += 1
            dur = _resolution_seconds(r)
            if dur is not None:
                resolved_by_bucket[bkey].append(dur)

    buckets: list[dict[str, Any]] = []
    for key, label, full_label in bucket_defs:
        durs = resolved_by_bucket.get(key, [])
        buckets.append({
            "key": str(key),
            "label": label,
            "full_label": full_label,
            "created_count": created_by_bucket.get(key, 0),
            "resolved_count": resolved_count_by_bucket.get(key, 0),
            "avg_resolution_seconds": _avg(durs),
            "median_resolution_seconds": _median(durs),
        })

    volume_chart = _build_column_chart(buckets, "created_count", kind="count")
    speed_chart = _build_column_chart(
        buckets,
        "median_resolution_seconds",
        kind="duration",
    )

    # Recording window start (mirrors backfill & retention cutoff)
    lookback_days = max(0, int(settings.SLACK_BACKFILL_DAYS))
    recording_start_label = ""
    recording_start_hint = ""
    start_marker: dict[str, Any] | None = None
    if lookback_days > 0:
        recording_start_ts = _request_window_cutoff(days=lookback_days, now=current.timestamp())
        recording_start_dt = datetime.fromtimestamp(recording_start_ts, tz=zone)
        recording_start_day = recording_start_dt.date()
        recording_start_label = recording_start_day.strftime("%d.%m.%Y")
        recording_start_hint = (
            f"Запись заявок ведётся с {recording_start_label} "
            f"(глубина проверки: {_days_ru(lookback_days)}). Более ранние заявки не хранятся."
        )
        if start_day <= recording_start_day < end_day:
            if bucket_unit == "hour":
                marker_key = str(recording_start_dt.hour)
            elif bucket_unit == "week":
                marker_key = (recording_start_day - timedelta(days=recording_start_day.weekday())).isoformat()
            else:
                marker_key = recording_start_day.isoformat()
            marker_label = (
                f"с {recording_start_dt:%H:%M}" if norm_period == "day" else f"с {recording_start_day:%d.%m}"
            )
            peak_bar = next((b for b in volume_chart["bars"] if b["show_peak"]), None)
            for b in volume_chart["bars"]:
                if b["key"] == marker_key:
                    mx = float(b["hit_x"])
                    right = float(volume_chart["right"])
                    if mx > right - 72:
                        anchor, label_x = "end", round(mx - 4, 1)
                    else:
                        anchor, label_x = "start", round(mx + 4, 1)
                    label_y = round(float(volume_chart["top"]) - 6, 1)
                    if (
                        peak_bar is not None
                        and abs(float(peak_bar["cx"]) - mx) < 56
                        and float(peak_bar["y"]) <= float(volume_chart["top"]) + 16
                    ):
                        label_y = round(float(volume_chart["top"]) + 12, 1)
                    start_marker = {
                        "x": round(mx, 1),
                        "label": marker_label,
                        "label_x": label_x,
                        "label_y": label_y,
                        "anchor": anchor,
                        "tooltip": recording_start_hint,
                    }
                    break
    volume_chart["start_marker"] = start_marker

    # Breakdowns
    handler_counts: dict[str, int] = defaultdict(int)
    handler_durs: dict[str, list[float]] = defaultdict(list)
    for r in resolved_rows:
        if r.handler_id and r.resolved_at is not None:
            handler_counts[r.handler_id] += 1
            dur = _resolution_seconds(r)
            if dur is not None:
                handler_durs[r.handler_id].append(dur)

    max_handler_cnt = max(handler_counts.values(), default=0)
    by_handler = [
        {
            "handler_id": hid,
            "name": user_names.get(hid, hid),
            "resolved_count": count,
            "bar_pct": round(100.0 * count / max_handler_cnt, 1) if max_handler_cnt else 0.0,
            "avg_resolution_seconds": _avg(handler_durs.get(hid, [])),
            "median_resolution_seconds": _median(handler_durs.get(hid, [])),
        }
        for hid, count in handler_counts.items()
    ]
    by_handler.sort(key=lambda item: (-item["resolved_count"], item["name"].lower()))

    chan_counts: dict[str, dict[str, int]] = defaultdict(
        lambda: {"created_count": 0, "resolved_count": 0, "open_count": 0}
    )
    for r in created_rows:
        chan_counts[r.channel_id]["created_count"] += 1
    for r in resolved_rows:
        chan_counts[r.channel_id]["resolved_count"] += 1
    for r in open_rows:
        chan_counts[r.channel_id]["open_count"] += 1

    max_chan_cnt = max((c["created_count"] for c in chan_counts.values()), default=0)
    by_channel = [
        {
            "channel_id": cid,
            "name": channel_names.get(cid, cid),
            **counts,
            "bar_pct": round(100.0 * counts["created_count"] / max_chan_cnt, 1) if max_chan_cnt else 0.0,
        }
        for cid, counts in chan_counts.items()
    ]
    by_channel.sort(key=lambda item: (-item["created_count"], item["name"].lower()))

    recent = []
    for r in recent_rows:
        text = (r.text or "").replace("\n", " ").strip()
        if len(text) > 140:
            text = text[:139].rstrip() + "…"
        created_dt = datetime.fromtimestamp(r.created_at, tz=zone)
        first_resp = (
            max(0.0, r.first_response_at - r.created_at) if r.first_response_at is not None else None
        )
        res_dur = _resolution_seconds(r)
        recent.append({
            "created_label": created_dt.strftime("%d.%m %H:%M"),
            "channel_name": channel_names.get(r.channel_id, r.channel_id),
            "requester_name": user_names.get(r.requester_id, r.requester_id),
            "handler_name": user_names.get(r.handler_id, r.handler_id) if r.handler_id else "—",
            "text": text,
            "first_response_seconds": first_resp,
            "resolution_seconds": res_dur,
            "status": "resolved" if r.resolved_at is not None else "open",
            "open_reason": (r.open_reason or "").strip() if r.resolved_at is None else "",
            "slack_url": slack_message_url(r.channel_id, r.ts) if r.resolved_at is None else "",
        })

    open_requests = []
    now_ts = current.timestamp()
    for r in open_rows[:50]:
        text = (r.text or "").replace("\n", " ").strip()
        if len(text) > 160:
            text = text[:159].rstrip() + "…"
        created_dt = datetime.fromtimestamp(r.created_at, tz=zone)
        open_requests.append({
            "created_label": created_dt.strftime("%d.%m %H:%M"),
            "age_seconds": max(0.0, now_ts - r.created_at),
            "channel_name": channel_names.get(r.channel_id, r.channel_id),
            "requester_name": user_names.get(r.requester_id, r.requester_id),
            "handler_name": user_names.get(r.handler_id, r.handler_id) if r.handler_id else "—",
            "text": text,
            "open_reason": (r.open_reason or "").strip(),
            "slack_url": slack_message_url(r.channel_id, r.ts),
        })

    channels = sorted(
        [{"id": cid, "name": channel_names.get(cid, cid)} for cid in all_channel_ids],
        key=lambda x: x["name"].lower(),
    )
    handlers = sorted(
        [{"id": hid, "name": user_names.get(hid, hid)} for hid in all_handler_ids],
        key=lambda x: x["name"].lower(),
    )

    return {
        "period": norm_period,
        "input_type": input_type,
        "input_value": input_value,
        "prev_ref": prev_ref,
        "next_ref": next_ref,
        "range_label": range_label,
        "date_from": bounds["date_from"],
        "date_to": bounds["date_to"],
        "prev_from": bounds["prev_from"],
        "prev_to": bounds["prev_to"],
        "next_from": bounds["next_from"],
        "next_to": bounds["next_to"],
        "bucket_unit": bucket_unit,
        "today": today.isoformat(),
        "week_from": week_from.isoformat(),
        "week_to": week_to.isoformat(),
        "month_from": month_from.isoformat(),
        "month_to": month_to.isoformat(),
        "channel_id": sel_channel,
        "handler_id": sel_handler,
        "stats": stats,
        "buckets": buckets,
        "volume_chart": volume_chart,
        "speed_chart": speed_chart,
        "by_handler": by_handler,
        "by_channel": by_channel,
        "open_requests": open_requests,
        "recent": recent,
        "channels": channels,
        "handlers": handlers,
        "backfill_days": lookback_days,
        "recording_start_label": recording_start_label,
        "recording_start_hint": recording_start_hint,
        "recheck_interval_seconds": max(0, int(settings.SLACK_THREAD_CHECK_INTERVAL_SECONDS)),
    }


# ── Socket Mode lifecycle ────────────────────────────────────────────────────

def _run_startup_tasks(client: Any) -> None:
    try:
        with SessionLocal() as session:
            pruned = prune_old_requests(session)
            if pruned:
                log.info("slack window pruned %d requests older than %d days", pruned, settings.SLACK_BACKFILL_DAYS)
    except Exception:
        log.exception("slack retention pruning failed")

    # Reaction checks are cheap and always run for in-window open requests.
    try:
        resolved = resolve_open_requests_by_reaction(client)
        if resolved:
            log.info("slack startup reaction check resolved %d open requests", resolved)
    except Exception:
        log.exception("slack startup reaction check failed")

    # Full thread/LLM re-check of already-open requests stays optional.
    if settings.SLACK_RECHECK_OPEN_ON_STARTUP:
        try:
            catch_up_open_requests(client)
        except Exception:
            log.exception("slack startup catch-up failed")
    else:
        log.info("slack startup catch-up skipped (SLACK_RECHECK_OPEN_ON_STARTUP=false)")

    try:
        summary = backfill_recent_history(client)
        log.info(
            "slack backfill scanned %d channels: saved=%d resolved=%d",
            summary["channels"], summary["saved"], summary["resolved"],
        )
    except Exception:
        log.exception("slack history backfill failed")


def _run_periodic_thread_checker(client: Any, stop_event: threading.Event) -> None:
    """Periodically evaluate open request threads once past the initial delay."""
    while True:
        interval = max(1.0, float(settings.SLACK_THREAD_CHECK_INTERVAL_SECONDS))
        if stop_event.wait(interval):
            return
        try:
            catch_up_open_requests(
                client,
                min_age_seconds=settings.SLACK_THREAD_CHECK_DELAY_SECONDS,
            )
        except Exception:
            log.exception("slack periodic thread check failed")


def start_listening() -> None:
    global _handler, _startup_thread, _stop_event
    if not enabled():
        return
    with _lock:
        if _handler is not None:
            return
        from slack_bolt import App as BoltApp
        from slack_bolt.adapter.socket_mode import SocketModeHandler

        bolt_app = BoltApp(token=settings.SLACK_BOT_TOKEN)

        @bolt_app.event("message")
        def _on_message(event, client):
            try:
                handle_message(event, client=client)
            except Exception:
                log.exception("slack message event handling failed")

        @bolt_app.event("reaction_added")
        def _on_reaction_added(event, client):
            try:
                handle_reaction_added(event, client=client)
            except Exception:
                log.exception("slack reaction_added event handling failed")

        handler = SocketModeHandler(bolt_app, settings.SLACK_APP_TOKEN)
        stop_event = threading.Event()
        _handler = handler
        _stop_event = stop_event

        def _boot():
            try:
                handler.connect()
                log.info("slack socket mode started")
            except Exception:
                log.exception("slack socket mode failed to connect")
                with _lock:
                    if globals()["_handler"] is handler:
                        globals()["_handler"] = None
                        globals()["_stop_event"] = None
                return
            _run_startup_tasks(bolt_app.client)
            _run_periodic_thread_checker(bolt_app.client, stop_event)

        _startup_thread = threading.Thread(target=_boot, name="slack-socket-boot", daemon=True)
        _startup_thread.start()


async def stop_listening() -> None:
    global _handler, _startup_thread, _stop_event
    with _lock:
        handler = _handler
        stop_event = _stop_event
        _handler = None
        _startup_thread = None
        _stop_event = None
    if stop_event is not None:
        stop_event.set()
    if handler is None:
        return
    try:
        await asyncio.to_thread(handler.close)
        log.info("slack socket mode stopped")
    except Exception:
        log.exception("slack socket mode failed to close cleanly")
