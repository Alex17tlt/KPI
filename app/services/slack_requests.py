"""Slack Socket Mode listener for tracking account requests and thread resolutions.

Follows the same single-process lifecycle pattern as `app.services.telegram`:
Socket Mode runs in background threads managed by slack_bolt, while startup
catch-up runs once on a daemon thread so FastAPI startup is never blocked.
"""
from __future__ import annotations

import asyncio
import logging
import re
import statistics
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.engine.calendar import local_date, tz, utcnow
from app.llm.client import LLMError, ask
from app.models import AccountRequest, SlackChannelSync

log = logging.getLogger("kpi.slack")

_ALLOWED_SUBTYPES = (None, "message_changed")
_IGNORED_CHANNEL_TYPES = frozenset({"im", "mpim"})
_YES_RE = re.compile(r"^\s*yes\b", re.IGNORECASE)

_lock = threading.Lock()
_handler: Any = None
_startup_thread: threading.Thread | None = None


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

def _classify_request(text: str) -> bool | None:
    """Return True/False if classified, or None if the LLM failed transiently."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if _matches_phrase(cleaned, settings.SLACK_REQUEST_PHRASES):
        return True

    prompt = (
        f"Message: {cleaned}\n"
        "Does this message represent a request to do something about an account?\n"
        "Examples of valid requests:\n"
        "- FB - очень долго прогружается, надо заменить прокси на более бодрый\n"
        "- JET MAGIC - Селфи\n"
        "- Проблема с оплатой\n"
        "- Пусть создадут пиксель по инструкции и назовут его\n\n"
        "Examples that are NOT requests:\n"
        "- AdTrust сделают новый соц или не? (just a question)\n"
        "- Какая-то лажа (just a comment)\n"
        "- И напомните мне пж вообще какие у нас есть агенты и какие у них условия (just a question)\n\n"
        'Reply with "yes" for a request, or "no" in any other case. No other text.'
    )
    try:
        raw = ask(prompt, model=_llm_model(), temperature=0.0, max_tokens=10)
    except LLMError as exc:
        log.warning("slack is_request LLM failed: %s", exc)
        return None
    return _reply_is_yes(raw)


def is_request(text: str) -> bool:
    """Return True if a top-level buyer message is an account request."""
    return bool(_classify_request(text))


def _format_thread(request_text: str, replies: list[dict[str, Any]]) -> str:
    lines = [f"[requester] {request_text.strip()}"]
    for msg in replies:
        text = (msg.get("text") or "").strip()
        if not text:
            continue
        role = "worker" if msg.get("user") in settings.SLACK_WORKER_IDS else "requester"
        lines.append(f"[{role}] {text}")
    return "\n".join(lines)


def is_resolved(
    request_text: str,
    replies: list[dict[str, Any]] | None,
    latest_reply_text: str,
) -> Literal["phrase", "llm"] | None:
    """Return 'phrase', 'llm', or None if the request does not appear resolved yet."""
    if settings.SLACK_RESOLUTION_PHRASES and _matches_phrase(
        latest_reply_text, settings.SLACK_RESOLUTION_PHRASES
    ):
        return "phrase"

    if replies is None:
        return None

    transcript = _format_thread(request_text, replies)
    prompt = (
        "Below is an account request from a Slack channel and its thread replies.\n"
        "Has a [worker] fulfilled/resolved the initial [requester] request?\n"
        'Answer "yes" ONLY if the request is actually completed (done, sent, replaced, issued, fixed, etc.).\n'
        'Answer "no" if the worker is only acknowledging, checking, asking a follow-up question, '
        "saying it is in progress, or if the outcome is still unclear.\n\n"
        f"{transcript}\n\n"
        'Reply with "yes" or "no" only. No other text.'
    )
    try:
        raw = ask(prompt, model=_llm_model(), temperature=0.0, max_tokens=10)
    except LLMError as exc:
        log.warning("slack is_resolved LLM failed: %s", exc)
        return None
    return "llm" if _reply_is_yes(raw) else None


# ── Slack Web API helpers ────────────────────────────────────────────────────

def fetch_parent_message(client: Any, channel_id: str, thread_ts: str) -> dict[str, Any] | None:
    if client is None:
        return None
    try:
        resp = client.conversations_replies(
            channel=channel_id, ts=thread_ts, limit=1, inclusive=True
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
            resp = client.conversations_replies(**kwargs)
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
            resp = client.conversations_list(**kwargs)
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
            resp = client.conversations_history(**kwargs)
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

    if not is_request(text):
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
    cutoff = time.time() - settings.SLACK_RETENTION_DAYS * 86400
    if parent_ts_float < cutoff:
        return None
    parent_text = (parent.get("text") or "").strip()
    if not is_request(parent_text):
        return None

    created = _save_request(session, channel_id, thread_ts, parent_user, parent_text, parent_ts_float)
    return created or session.get(AccountRequest, (channel_id, thread_ts))


def _handle_thread_reply(
    session: Session,
    client: Any,
    channel_id: str,
    thread_ts: str,
    ts: str,
    ts_float: float,
    user_id: str,
    text: str,
) -> str:
    if user_id not in settings.SLACK_WORKER_IDS:
        return "ignored"

    req = session.get(AccountRequest, (channel_id, thread_ts))
    if req is None:
        req = _backfill_parent(session, client, channel_id, thread_ts)
        if req is None:
            return "ignored"

    if req.resolved_at is not None:
        return "ignored"

    first_response_set = False
    if req.first_response_at is None:
        req.first_response_at = ts_float
        req.handler_id = user_id
        first_response_set = True

    # Phrase check first — skips both Slack history fetch and LLM call when matched.
    method = is_resolved(req.text, replies=None, latest_reply_text=text)
    if method is None:
        raw_thread = fetch_thread_replies(client, channel_id, thread_ts)
        replies = _replies_without_parent(raw_thread, thread_ts)
        if not any(m.get("ts") == ts for m in replies):
            replies.append({"user": user_id, "ts": ts, "text": text})
            replies.sort(key=lambda m: _parse_ts(m.get("ts")) or 0.0)
        method = is_resolved(req.text, replies=replies, latest_reply_text=text)

    if method is not None:
        req.resolved_at = ts_float
        req.handler_id = user_id
        req.resolved_by = method
        session.commit()
        log.info("slack request resolved channel=%s ts=%s by=%s via=%s", channel_id, thread_ts, user_id, method)
        return "resolved"

    if first_response_set:
        session.commit()
        return "first_response"
    return "still_open"


def handle_message(event: dict[str, Any], client: Any = None, db: Session | None = None) -> str:
    """Process a single Slack `message` event. Returns a short outcome label."""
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

    def apply(session: Session) -> str:
        if is_thread_reply:
            return _handle_thread_reply(
                session, client, str(channel_id), str(thread_ts), str(ts), ts_float, str(user_id), text
            )
        return _handle_top_level(
            session, str(channel_id), str(ts), ts_float, str(user_id), text, subtype
        )

    return _with_db(db, apply)


# ── Startup catch-up & retention ─────────────────────────────────────────────

def prune_old_requests(db: Session, retention_days: int | None = None, *, now: float | None = None) -> int:
    """Delete resolved requests older than `retention_days`. Returns deleted row count."""
    days = settings.SLACK_RETENTION_DAYS if retention_days is None else retention_days
    cutoff = (time.time() if now is None else now) - days * 86400
    result = db.execute(
        delete(AccountRequest).where(
            AccountRequest.resolved_at.is_not(None),
            AccountRequest.resolved_at < cutoff,
        )
    )
    db.commit()
    return int(result.rowcount or 0)


def _evaluate_thread_replies(session: Session, client: Any, req: AccountRequest) -> bool:
    """Inspect a request's thread replies for first response and resolution.

    Returns True if the request was newly marked resolved.
    """
    raw_thread = fetch_thread_replies(client, req.channel_id, req.ts)
    replies = _replies_without_parent(raw_thread, req.ts)
    worker_replies = [
        m for m in replies if m.get("user") in settings.SLACK_WORKER_IDS
    ]
    if not worker_replies:
        return False

    changed = False
    prev_first = req.first_response_at
    earliest = worker_replies[0]
    earliest_ts = _parse_ts(earliest.get("ts"))
    if req.first_response_at is None and earliest_ts is not None:
        req.first_response_at = earliest_ts
        req.handler_id = str(earliest.get("user"))
        changed = True

    unseen_worker_replies = [
        m
        for m in worker_replies
        if prev_first is None or (_parse_ts(m.get("ts")) or 0.0) > prev_first
    ]
    if not unseen_worker_replies:
        if changed:
            session.commit()
        return False

    # 1. Check resolution phrases across unseen worker replies (cheap, no LLM).
    resolved_msg: dict[str, Any] | None = None
    method: str | None = None
    if settings.SLACK_RESOLUTION_PHRASES:
        for m in unseen_worker_replies:
            if _matches_phrase(m.get("text") or "", settings.SLACK_RESOLUTION_PHRASES):
                resolved_msg = m
                method = "phrase"
                break

    # 2. Fallback: ask LLM once with the full thread up to the latest worker reply.
    if method is None:
        latest_worker = unseen_worker_replies[-1]
        method = is_resolved(
            req.text,
            replies=replies,
            latest_reply_text=(latest_worker.get("text") or "").strip(),
        )
        if method is not None:
            resolved_msg = latest_worker

    newly_resolved = False
    if method is not None and resolved_msg is not None:
        resolved_ts = _parse_ts(resolved_msg.get("ts"))
        if resolved_ts is not None:
            req.resolved_at = resolved_ts
            req.handler_id = str(resolved_msg.get("user"))
            req.resolved_by = method
            changed = True
            newly_resolved = True
            log.info(
                "slack catch-up resolved channel=%s ts=%s by=%s via=%s",
                req.channel_id, req.ts, req.handler_id, method,
            )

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
        for channel_id in channels:
            sync = session.get(SlackChannelSync, channel_id)
            oldest_ts = max(cutoff_ts, sync.last_scanned_ts) if sync is not None else cutoff_ts
            messages, ok = fetch_channel_history(client, channel_id, oldest_ts)
            if not ok:
                continue

            new_watermark: float | None = None
            halted_on_error = False

            for msg in messages:
                ts_raw = msg.get("ts")
                ts_float = _parse_ts(ts_raw)
                if ts_float is None:
                    continue

                # Advance past non-candidate messages (thread replies, bots, joins, workers).
                thread_ts = msg.get("thread_ts")
                is_reply = bool(thread_ts and thread_ts != ts_raw)
                if is_reply or not _is_valid_user_message(msg) or msg.get("user") in settings.SLACK_WORKER_IDS:
                    if not halted_on_error:
                        new_watermark = ts_float
                    continue

                ts = str(ts_raw)
                existing = session.get(AccountRequest, (channel_id, ts))
                if existing is not None:
                    if not halted_on_error:
                        new_watermark = ts_float
                    continue

                text = (msg.get("text") or "").strip()
                verdict = _classify_request(text)
                if verdict is None:
                    # Transient LLM failure: do not advance watermark past this message.
                    halted_on_error = True
                    continue

                if verdict:
                    req = _save_request(session, channel_id, ts, str(msg.get("user")), text, ts_float)
                    if req is not None:
                        summary["saved"] += 1
                        has_replies = bool((msg.get("reply_count") or 0) > 0 or msg.get("latest_reply"))
                        if has_replies:
                            summary["checked_keys"].add((channel_id, ts))
                            if _evaluate_thread_replies(session, client, req):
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


def catch_up_open_requests(
    client: Any,
    db: Session | None = None,
    *,
    skip_keys: set[tuple[str, str]] | None = None,
) -> int:
    """Inspect open requests for worker replies missed while offline. Returns count newly resolved."""
    if client is None:
        return 0
    skipped = skip_keys or set()

    def apply(session: Session) -> int:
        open_reqs = list(
            session.scalars(
                select(AccountRequest)
                .where(AccountRequest.resolved_at.is_(None))
                .order_by(AccountRequest.created_at)
            )
        )
        resolved_count = 0
        for req in open_reqs:
            if (req.channel_id, req.ts) in skipped:
                continue
            if _evaluate_thread_replies(session, client, req):
                resolved_count += 1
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
        max(0.0, r.resolved_at - r.created_at)
        for r in resolved_rows
        if r.resolved_at is not None
    ]
    first_response_durations = [
        max(0.0, r.first_response_at - r.created_at)
        for r in created_rows
        if r.first_response_at is not None
    ]

    handler_durations: dict[str, list[float]] = defaultdict(list)
    for r in resolved_rows:
        if r.handler_id and r.resolved_at is not None:
            handler_durations[r.handler_id].append(max(0.0, r.resolved_at - r.created_at))

    by_handler = [
        {
            "handler_id": hid,
            "resolved_count": len(durs),
            "avg_resolution_seconds": _avg(durs),
            "median_resolution_seconds": _median(durs),
        }
        for hid, durs in handler_durations.items()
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


# ── Socket Mode lifecycle ────────────────────────────────────────────────────

def _run_startup_tasks(client: Any) -> None:
    try:
        with SessionLocal() as session:
            pruned = prune_old_requests(session)
            if pruned:
                log.info("slack retention pruned %d old resolved requests", pruned)
    except Exception:
        log.exception("slack retention pruning failed")

    checked_keys: set[tuple[str, str]] = set()
    try:
        summary = backfill_recent_history(client)
        checked_keys = summary["checked_keys"]
        if summary["saved"] or summary["resolved"]:
            log.info(
                "slack backfill scanned %d channels: saved=%d resolved=%d",
                summary["channels"], summary["saved"], summary["resolved"],
            )
    except Exception:
        log.exception("slack history backfill failed")

    try:
        resolved = catch_up_open_requests(client, skip_keys=checked_keys)
        if resolved:
            log.info("slack catch-up resolved %d requests", resolved)
    except Exception:
        log.exception("slack startup catch-up failed")


def start_listening() -> None:
    global _handler, _startup_thread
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

        handler = SocketModeHandler(bolt_app, settings.SLACK_APP_TOKEN)
        _handler = handler

        def _boot():
            try:
                handler.connect()
                log.info("slack socket mode started")
            except Exception:
                log.exception("slack socket mode failed to connect")
                with _lock:
                    if globals()["_handler"] is handler:
                        globals()["_handler"] = None
                return
            _run_startup_tasks(bolt_app.client)

        _startup_thread = threading.Thread(target=_boot, name="slack-socket-boot", daemon=True)
        _startup_thread.start()


async def stop_listening() -> None:
    global _handler, _startup_thread
    with _lock:
        handler = _handler
        _handler = None
        _startup_thread = None
    if handler is None:
        return
    try:
        await asyncio.to_thread(handler.close)
        log.info("slack socket mode stopped")
    except Exception:
        log.exception("slack socket mode failed to close cleanly")
