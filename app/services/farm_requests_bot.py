"""Telegram bot for structured department requests (two operators, long-polling).

Follows the exact lifecycle pattern of `app.services.telegram`:
`getUpdates` runs inside the FastAPI lifespan via `start_polling()` / `stop_polling()`.
Wizard state is stored in `farm_requests_tg_sessions` so restarts never lose drafts.
Requester tag and preferred operator are stored in `farm_requests_tg_users`.
"""
from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.engine.calendar import parse_ts, utcnow
from app.models import (
    Department,
    FarmRequest,
    FarmRequestTgSession,
    FarmRequestTgUser,
    FarmSocialAccount,
    RequestShareLink,
)
from app.security import new_token
from app.services import ecards_sync, nocodb_sync
from app.services.farm_accounts import find_requester_socials, record_issued_assets
from app.services.farm_requests_fields import (
    CONSUMABLE_TYPES,
    PRIORITIES,
    consumable_label,
    format_completion_lines,
    format_cost,
    format_creation_lines,
    SASHA_ISSUE_KINDS,
    SASHA_NEW_ISSUE_KIND_KEYS,
    is_sasha_request_kind,
    request_kind_label,
    sasha_kind_needs_soc,
    sasha_quantity_label,
    status_label,
    validate_ad_account_ids,
    validate_ad_accounts_count,
    validate_bm_id,
    validate_card_number,
    validate_completion_data,
    validate_cost,
    validate_creation_data,
    validate_issued_values,
    validate_sasha_completion_data,
    validate_sasha_creation_data,
    validate_single_ad_account_id,
    validate_soc_name,
    validate_tag,
    validate_target_bm,
    validate_target_soc,
    validate_tz_currency,
)

log = logging.getLogger("kpi.farm_requests_tg")

_offset = 0
_task: asyncio.Task | None = None
_remind_task: asyncio.Task | None = None
_nocodb_task: asyncio.Task | None = None
_ecards_task: asyncio.Task | None = None

_OPEN_STATUSES = ("new", "in_progress")
_TERMINAL_STATUSES = ("done", "cancelled")

_CB_MENU_CREATE = "dr:menu:create"
_CB_MENU_CREATE_FOR_BUYER = "dr:menu:create_for"
_CB_MENU_MINE = "dr:menu:mine"
_CB_MENU_MY_STATS = "dr:menu:my_stats"
_CB_MENU_ACTIVE = "dr:menu:active"
_CB_MENU_CHANGE_TAG = "dr:menu:tag"
_CB_MENU_CHANGE_OP = "dr:menu:op"
_CB_WIZ_NEW_SOC = "dr:wiz:new_soc"
_CB_WIZ_NEW_BM = "dr:wiz:new_bm"
_CB_WIZ_SKIP_TZ = "dr:wiz:skip_tz"
_CB_WIZ_CONFIRM = "dr:wiz:confirm"
_CB_WIZ_CANCEL = "dr:wiz:cancel"
_CB_WIZ_SKIP_CANCEL_REASON = "dr:wiz:skip_reason"
_CB_WIZ_EDIT_BACK = "dr:wiz:edit_back"
_CB_WIZ_SASHA_SOC_MANUAL = "dr:wiz:s_soc_manual"

_CREATE_FORM_STEPS = (
    "target_soc",
    "target_bm",
    "consumable_type",
    "ad_accounts_count",
    "tz_currency",
    "priority",
)
_EDITABLE_STEPS = (
    "tag",
    "operator",
    "on_behalf_requester",
    "target_soc",
    "target_bm",
    "consumable_type",
    "ad_accounts_count",
    "tz_currency",
    "priority",
    "sasha_kind",
    "sasha_soc",
)


def enabled() -> bool:
    return bool(settings.FARM_REQUESTS_TELEGRAM_BOT_TOKEN)


def _with_db(db: Session | None, fn):
    if db is not None:
        return fn(db)
    with SessionLocal() as session:
        return fn(session)


def _operators() -> list[dict[str, str]]:
    slots = [
        (settings.FARM_OPERATOR_EGOR_TG_ID, settings.FARM_OPERATOR_EGOR_NAME or "Егор"),
        (settings.FARM_OPERATOR_SASHA_TG_ID, settings.FARM_OPERATOR_SASHA_NAME or "Саша"),
    ]
    seen: list[dict[str, str]] = []
    ids: set[str] = set()
    for raw_id, name in slots:
        uid = (raw_id or "").strip()
        if uid and uid not in ids:
            seen.append({"id": uid, "name": (name or uid).strip() or uid})
            ids.add(uid)
    if seen:
        return seen
    raw = settings.FARM_REQUESTS_OPERATOR_TG_ID or ""
    fallback_names = [
        settings.FARM_OPERATOR_EGOR_NAME or "Егор",
        settings.FARM_OPERATOR_SASHA_NAME or "Саша",
    ]
    for idx, part in enumerate(raw.split(",")):
        uid = part.strip()
        if uid and uid not in ids:
            name = fallback_names[idx] if idx < len(fallback_names) else uid
            seen.append({"id": uid, "name": name})
            ids.add(uid)
    return seen


def _operator_ids() -> list[str]:
    return [op["id"] for op in _operators()]


def _operator_name(tg_user_id: str | int | None) -> str:
    uid = str(tg_user_id or "").strip()
    for op in _operators():
        if op["id"] == uid:
            return op["name"]
    return uid


def _is_operator(tg_user_id: str | int) -> bool:
    return str(tg_user_id) in _operator_ids()


def _is_sasha_operator(tg_user_id: str | int | None) -> bool:
    sasha_id = (settings.FARM_OPERATOR_SASHA_TG_ID or "").strip()
    if not sasha_id:
        return False
    return str(tg_user_id or "").strip() == sasha_id


def _is_sasha_draft(draft: dict[str, Any]) -> bool:
    if is_sasha_request_kind(draft.get("request_kind")):
        return True
    return _is_sasha_operator(draft.get("assigned_operator_tg_id"))


def _first_form_step(draft: dict[str, Any]) -> str:
    return "sasha_action" if _is_sasha_operator(draft.get("assigned_operator_tg_id")) else "target_soc"


def _tg_user_name(user_obj: dict[str, Any] | None) -> str:
    if not user_obj:
        return ""
    first = (user_obj.get("first_name") or "").strip()
    last = (user_obj.get("last_name") or "").strip()
    username = (user_obj.get("username") or "").strip()
    full = " ".join(p for p in (first, last) if p).strip()
    if full and username:
        return f"{full} (@{username})"
    return full or (f"@{username}" if username else str(user_obj.get("id") or ""))


def _resolve_department_id(session: Session, queue_key: str) -> int | None:
    dept = session.scalar(
        select(Department.id)
        .where(Department.request_queue_key == queue_key, Department.active.is_(True))
        .limit(1)
    )
    return dept


def assigned_operator_id(req: FarmRequest) -> str:
    data = req.creation_data_json or {}
    assigned = str(data.get("assigned_operator_tg_id") or "").strip()
    if assigned:
        return assigned
    return str(req.operator_tg_id or "").strip()


def _can_operate_request(req: FarmRequest, tg_user_id: str) -> bool:
    if not _is_operator(tg_user_id):
        return False
    assigned = assigned_operator_id(req)
    if not assigned:
        return True
    return str(tg_user_id) == assigned


def _get_or_create_profile(session: Session, tg_user_id: str) -> FarmRequestTgUser:
    profile = session.get(FarmRequestTgUser, tg_user_id)
    if profile is None:
        profile = FarmRequestTgUser(
            tg_user_id=tg_user_id,
            tag="",
            preferred_operator_tg_id="",
            updated_at=time.time(),
        )
        session.add(profile)
        session.commit()
        session.refresh(profile)
    if not (profile.tag or "").strip():
        last_tag = session.scalar(
            select(FarmRequest.tag)
            .where(
                FarmRequest.requester_tg_id == tg_user_id,
                FarmRequest.tag != "",
            )
            .order_by(FarmRequest.created_at.desc())
            .limit(1)
        )
        if last_tag:
            profile.tag = str(last_tag)[:120]
            profile.updated_at = time.time()
            session.commit()
    return profile


def _save_profile_tag(session: Session, tg_user_id: str, tag: str) -> FarmRequestTgUser:
    profile = _get_or_create_profile(session, tg_user_id)
    profile.tag = tag
    profile.updated_at = time.time()
    session.commit()
    return profile


def _save_profile_operator(session: Session, tg_user_id: str, operator_tg_id: str) -> FarmRequestTgUser:
    profile = _get_or_create_profile(session, tg_user_id)
    profile.preferred_operator_tg_id = operator_tg_id
    profile.updated_at = time.time()
    session.commit()
    return profile


def _profile_tag(session: Session, tg_user_id: str) -> str:
    return (_get_or_create_profile(session, tg_user_id).tag or "").strip()


def _preferred_operator_id(session: Session, tg_user_id: str) -> str:
    preferred = (_get_or_create_profile(session, tg_user_id).preferred_operator_tg_id or "").strip()
    if preferred and preferred in _operator_ids():
        return preferred
    ops = _operator_ids()
    if len(ops) == 1:
        return ops[0]
    return ""


def _known_requesters(session: Session, *, limit: int = 30) -> list[dict[str, str]]:
    """Return registered non-operator bot users who have a saved tag, enriched with latest name/chat."""
    op_ids = set(_operator_ids())
    users = list(
        session.scalars(
            select(FarmRequestTgUser)
            .where(FarmRequestTgUser.tag != "")
            .order_by(FarmRequestTgUser.updated_at.desc())
        )
    )
    meta_by_id: dict[str, tuple[str, str]] = {}
    recent_reqs = list(
        session.scalars(
            select(FarmRequest)
            .order_by(FarmRequest.created_at.desc(), FarmRequest.id.desc())
            .limit(500)
        )
    )
    for req in recent_reqs:
        uid = str(req.requester_tg_id or "").strip()
        if uid and uid not in meta_by_id:
            meta_by_id[uid] = (
                str(req.requester_name or "").strip(),
                str(req.requester_tg_chat_id or uid).strip(),
            )
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for u in users:
        uid = str(u.tg_user_id or "").strip()
        tag = str(u.tag or "").strip()
        if not uid or not tag or uid in op_ids or uid in seen:
            continue
        seen.add(uid)
        req_name, chat_id = meta_by_id.get(uid, ("", uid))
        out.append({
            "tg_user_id": uid,
            "chat_id": chat_id or uid,
            "tag": tag,
            "name": req_name or tag,
        })
    out.sort(key=lambda x: (x["tag"].lower(), x["name"].lower()))
    return out[:limit]


# ── Pure state-transition helpers (unit-testable without Telegram HTTP) ───────

def create_request(
    db: Session,
    *,
    queue_key: str,
    requester_tg_id: str,
    requester_tg_chat_id: str,
    requester_name: str,
    creation_data: dict[str, Any],
    department_id: int | None = None,
    auto_take: bool = False,
    now: float | None = None,
) -> FarmRequest:
    raw_kind = str(creation_data.get("request_kind") or "").strip()
    is_sasha = is_sasha_request_kind(raw_kind)
    cleaned = validate_sasha_creation_data(creation_data) if is_sasha else validate_creation_data(creation_data)
    request_kind = cleaned.get("request_kind") or "standard"
    ts = time.time() if now is None else float(now)
    dept_id = department_id if department_id is not None else _resolve_department_id(db, queue_key)
    assigned_id = str(cleaned.get("assigned_operator_tg_id") or "").strip() or None
    assigned_name = str(cleaned.get("assigned_operator_name") or "").strip()
    if assigned_id and not assigned_name:
        assigned_name = _operator_name(assigned_id)
        cleaned["assigned_operator_name"] = assigned_name
    req = FarmRequest(
        queue_key=queue_key,
        department_id=dept_id,
        status="in_progress" if auto_take else "new",
        request_kind=request_kind,
        requester_tg_id=str(requester_tg_id),
        requester_tg_chat_id=str(requester_tg_chat_id),
        requester_name=(requester_name or str(requester_tg_id))[:200],
        operator_tg_id=assigned_id,
        operator_name=(assigned_name or "")[:200],
        tag=cleaned["tag"],
        consumable_type=cleaned["consumable_type"],
        priority=cleaned["priority"],
        needs_new_soc=cleaned["needs_new_soc"],
        ad_accounts_count=cleaned["ad_accounts_count"],
        creation_data_json=cleaned,
        completion_data_json={},
        created_at=ts,
        taken_at=ts if auto_take else None,
        updated_at=ts,
    )
    db.add(req)
    db.commit()
    db.refresh(req)
    return req


def take_request(
    db: Session,
    req_id: int,
    *,
    operator_tg_id: str,
    operator_name: str = "",
    now: float | None = None,
) -> FarmRequest:
    req = db.get(FarmRequest, req_id)
    if req is None:
        raise ValueError("Заявка не найдена.")
    if req.status != "new":
        raise ValueError(f"Заявку #{req.id} нельзя взять в работу (статус: {status_label(req.status)}).")
    assigned = assigned_operator_id(req)
    if assigned and str(operator_tg_id) != assigned:
        raise ValueError("Эта заявка назначена другому оператору.")
    ts = time.time() if now is None else float(now)
    req.status = "in_progress"
    req.operator_tg_id = str(operator_tg_id)
    req.operator_name = (operator_name or _operator_name(operator_tg_id) or str(operator_tg_id))[:200]
    req.taken_at = ts
    req.updated_at = ts
    db.commit()
    db.refresh(req)
    return req


def complete_request(
    db: Session,
    req_id: int,
    *,
    operator_tg_id: str,
    operator_name: str = "",
    completion_data: dict[str, Any],
    now: float | None = None,
) -> FarmRequest:
    req = db.get(FarmRequest, req_id)
    if req is None:
        raise ValueError("Заявка не найдена.")
    if req.status != "in_progress":
        raise ValueError(f"Заявку #{req.id} нельзя завершить (статус: {status_label(req.status)}).")
    assigned = assigned_operator_id(req)
    if assigned and str(operator_tg_id) != assigned:
        raise ValueError("Эта заявка назначена другому оператору.")
    is_sasha = is_sasha_request_kind(req.request_kind)
    if is_sasha:
        cleaned = validate_sasha_completion_data(
            completion_data,
            request_kind=req.request_kind,
            creation_data=req.creation_data_json or {},
        )
    else:
        cleaned = validate_completion_data(completion_data)
    ts = time.time() if now is None else float(now)
    if req.taken_at is None:
        req.taken_at = ts
    req.status = "done"
    req.operator_tg_id = str(operator_tg_id)
    req.operator_name = (operator_name or req.operator_name or str(operator_tg_id))[:200]
    req.completion_data_json = cleaned
    req.cost = cleaned.get("cost") if not is_sasha else None
    req.resolved_at = ts
    req.updated_at = ts
    record_issued_assets(
        db,
        req,
        mark_nocodb_pending=bool(is_sasha and nocodb_sync.push_enabled()),
    )
    db.commit()
    db.refresh(req)
    return req


def cancel_request(
    db: Session,
    req_id: int,
    *,
    actor_tg_id: str,
    is_operator: bool,
    reason: str = "",
    now: float | None = None,
) -> FarmRequest:
    req = db.get(FarmRequest, req_id)
    if req is None:
        raise ValueError("Заявка не найдена.")
    if req.status in _TERMINAL_STATUSES:
        raise ValueError(f"Заявка #{req.id} уже закрыта (статус: {status_label(req.status)}).")
    if is_operator:
        if req.status not in _OPEN_STATUSES:
            raise ValueError("Нельзя отменить заявку в текущем статусе.")
        assigned = assigned_operator_id(req)
        if assigned and str(actor_tg_id) != assigned:
            raise ValueError("Эта заявка назначена другому оператору.")
    else:
        if str(actor_tg_id) != req.requester_tg_id:
            raise ValueError("Отменить чужую заявку нельзя.")
        if req.status != "new":
            raise ValueError("Заявку уже взяли в работу — отменить может только оператор.")
    ts = time.time() if now is None else float(now)
    req.status = "cancelled"
    req.cancel_reason = (reason or "").strip()[:1000]
    req.resolved_at = ts
    req.updated_at = ts
    db.commit()
    db.refresh(req)
    return req


# ── Telegram Bot API transport ────────────────────────────────────────────────

def _post(method: str, payload: dict[str, Any], timeout: float = 10) -> dict[str, Any] | None:
    if not enabled():
        return None
    url = f"https://api.telegram.org/bot{settings.FARM_REQUESTS_TELEGRAM_BOT_TOKEN}/{method}"
    try:
        response = httpx.post(url, json=payload, timeout=timeout)
        data = response.json()
    except Exception:
        log.exception("farm_requests_tg %s failed", method)
        return None
    if not data.get("ok"):
        desc = str(data.get("description") or "")
        if "message is not modified" in desc.lower():
            return data
        log.warning("farm_requests_tg %s rejected: %s", method, desc)
        return None
    return data


def _send_message(
    chat_id: str,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
) -> int | None:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    resp = _post("sendMessage", payload, timeout=10)
    result = (resp or {}).get("result") or {}
    msg_id = result.get("message_id")
    return int(msg_id) if msg_id is not None else None


def _edit_message(
    chat_id: str,
    message_id: int,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": reply_markup if reply_markup is not None else {"inline_keyboard": []},
    }
    _post("editMessageText", payload, timeout=10)


def _answer_callback(callback_id: str, text: str = "", *, show_alert: bool = False) -> None:
    payload: dict[str, Any] = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text[:200]
        payload["show_alert"] = show_alert
    _post("answerCallbackQuery", payload, timeout=5)


# ── Card formatting & keyboards ───────────────────────────────────────────────

def _status_emoji(status: str) -> str:
    return {"new": "🆕", "in_progress": "⏳", "done": "✅", "cancelled": "❌"}.get(status, "•")


def format_request_card(req: FarmRequest, *, for_operator: bool = False) -> str:
    esc = html.escape
    urgent_tag = " · 🔥 <b>СРОЧНО</b>" if req.priority == "urgent" else ""
    header = f"<b>Заявка #{req.id}</b>{urgent_tag}"
    lines = [
        header,
        f"<b>Статус:</b> {_status_emoji(req.status)} {esc(status_label(req.status))}",
    ]
    if for_operator:
        lines.append(f"<b>От:</b> {esc(req.requester_name or req.requester_tg_id)}")
    elif req.operator_name:
        lines.append(f"<b>Исполнитель:</b> {esc(req.operator_name)}")
    lines.append("")
    lines.extend(format_creation_lines(req.creation_data_json or {}))
    if req.status == "done" and req.completion_data_json:
        lines.append("")
        lines.append("<b>Результат выполнения:</b>")
        lines.extend(format_completion_lines(
            req.completion_data_json,
            currency=settings.FARM_REQUESTS_COST_CURRENCY,
            request_kind=req.request_kind or "",
        ))
    if req.status == "cancelled" and req.cancel_reason:
        lines.append("")
        lines.append(f"<b>Причина отмены:</b> {esc(req.cancel_reason)}")
    return "\n".join(lines)


def _operator_markup(req: FarmRequest) -> dict[str, Any] | None:
    if req.status == "new":
        return {"inline_keyboard": [
            [{"text": "🛠 Принять в работу", "callback_data": f"dr:take:{req.id}"}],
            [{"text": "❌ Отменить", "callback_data": f"dr:cancel:{req.id}"}],
        ]}
    if req.status == "in_progress":
        return {"inline_keyboard": [
            [{"text": "✅ Завершить", "callback_data": f"dr:done:{req.id}"}],
            [{"text": "❌ Отменить", "callback_data": f"dr:cancel:{req.id}"}],
        ]}
    return None


def _requester_markup(req: FarmRequest) -> dict[str, Any] | None:
    if req.status == "new":
        return {"inline_keyboard": [
            [{"text": "❌ Отменить заявку", "callback_data": f"dr:cancel:{req.id}"}],
        ]}
    return None


def _operator_cards(req: FarmRequest) -> dict[str, int]:
    cards: dict[str, int] = {}
    stored = (req.creation_data_json or {}).get("_operator_cards")
    if isinstance(stored, dict):
        for chat_id, msg_id in stored.items():
            if chat_id and msg_id is not None:
                try:
                    cards[str(chat_id)] = int(msg_id)
                except (TypeError, ValueError):
                    pass
    if req.operator_tg_chat_id and req.operator_tg_message_id:
        cards.setdefault(str(req.operator_tg_chat_id), int(req.operator_tg_message_id))
    return cards


def _sync_cards(
    req: FarmRequest,
    *,
    extra_operator_card: tuple[str, int] | None = None,
) -> None:
    op_text = format_request_card(req, for_operator=True)
    op_markup = _operator_markup(req)
    targets: list[tuple[str, int]] = list(_operator_cards(req).items())
    if extra_operator_card is not None and extra_operator_card[0] and extra_operator_card[1]:
        if extra_operator_card not in targets:
            targets.append(extra_operator_card)
    for chat_id, msg_id in targets:
        _edit_message(chat_id, msg_id, op_text, reply_markup=op_markup)
    if req.requester_tg_chat_id and req.requester_tg_message_id:
        _edit_message(
            req.requester_tg_chat_id,
            req.requester_tg_message_id,
            format_request_card(req, for_operator=False),
            reply_markup=_requester_markup(req),
        )


def _main_menu_markup(session: Session, tg_user_id: str) -> dict[str, Any]:
    rows = [
        [{"text": "➕ Создать заявку", "callback_data": _CB_MENU_CREATE}],
        [{"text": "📋 Мои заявки", "callback_data": _CB_MENU_MINE}],
        [{"text": "📊 Моя статистика", "callback_data": _CB_MENU_MY_STATS}],
    ]
    if _is_operator(tg_user_id):
        rows.append([{"text": "📝 Внести заявку (вне бота)", "callback_data": _CB_MENU_CREATE_FOR_BUYER}])
        rows.append([{"text": "🗂 Активные заявки", "callback_data": _CB_MENU_ACTIVE}])
    profile = _get_or_create_profile(session, tg_user_id)
    if (profile.tag or "").strip():
        rows.append([{"text": "🏷 Сменить тэг", "callback_data": _CB_MENU_CHANGE_TAG}])
    if len(_operator_ids()) > 1:
        rows.append([{"text": "👤 Сменить оператора", "callback_data": _CB_MENU_CHANGE_OP}])
    return {"inline_keyboard": rows}


def _profile_summary(session: Session, tg_user_id: str) -> str:
    profile = _get_or_create_profile(session, tg_user_id)
    lines: list[str] = []
    tag = (profile.tag or "").strip()
    if tag:
        lines.append(f"<b>Тэг:</b> {html.escape(tag)}")
    preferred = _preferred_operator_id(session, tg_user_id)
    if preferred:
        lines.append(f"<b>Оператор:</b> {html.escape(_operator_name(preferred))}")
    return "\n".join(lines)


def _send_main_menu(session: Session, chat_id: str, tg_user_id: str) -> None:
    header = "Фарм заявки"
    summary = _profile_summary(session, tg_user_id)
    text = f"<b>{header}</b>\nВыберите действие:"
    if summary:
        text = f"<b>{header}</b>\n{summary}\n\nВыберите действие:"
    _send_message(
        chat_id,
        text,
        reply_markup=_main_menu_markup(session, tg_user_id),
    )


# ── Wizard session helpers ────────────────────────────────────────────────────

def _set_session(
    session: Session,
    *,
    tg_user_id: str,
    chat_id: str,
    flow: str,
    step: str,
    draft: dict[str, Any] | None = None,
    target_request_id: int | None = None,
    prompt_message_id: int | None = None,
) -> FarmRequestTgSession:
    wiz = session.get(FarmRequestTgSession, tg_user_id)
    if wiz is None:
        wiz = FarmRequestTgSession(
            tg_user_id=tg_user_id,
            chat_id=chat_id,
            flow=flow,
            step=step,
            target_request_id=target_request_id,
            draft_json=dict(draft or {}),
            prompt_message_id=prompt_message_id,
            updated_at=time.time(),
        )
        session.add(wiz)
    else:
        wiz.chat_id = chat_id
        wiz.flow = flow
        wiz.step = step
        wiz.target_request_id = target_request_id
        wiz.draft_json = dict(draft or {})
        wiz.prompt_message_id = prompt_message_id
        wiz.updated_at = time.time()
    session.commit()
    return wiz


def _clear_session(session: Session, tg_user_id: str) -> None:
    wiz = session.get(FarmRequestTgSession, tg_user_id)
    if wiz is not None:
        session.delete(wiz)
        session.commit()


# ── Wizard prompt helpers ─────────────────────────────────────────────────────

def _prompt_tag(
    session: Session,
    chat_id: str,
    tg_user_id: str,
    *,
    flow: str,
    draft: dict[str, Any] | None = None,
    intro: str = "",
) -> None:
    prefix = f"{intro}\n\n" if intro else ""
    msg_id = _send_message(
        chat_id,
        f"{prefix}<b>Укажите ваш тэг.</b>\nОн сохранится и больше не будет запрашиваться.\n<i>(/cancel — отменить)</i>",
    )
    _set_session(
        session,
        tg_user_id=tg_user_id,
        chat_id=chat_id,
        flow=flow,
        step="tag",
        draft=draft or {},
        prompt_message_id=msg_id,
    )


def _operator_choice_markup() -> dict[str, Any]:
    buttons = [
        [{"text": op["name"], "callback_data": f"dr:wiz:op:{op['id']}"}]
        for op in _operators()
    ]
    buttons.append([{"text": "✖ Отмена", "callback_data": _CB_WIZ_CANCEL}])
    return {"inline_keyboard": buttons}


def _prompt_operator_choice(
    session: Session,
    chat_id: str,
    tg_user_id: str,
    *,
    flow: str,
    draft: dict[str, Any] | None = None,
) -> None:
    preferred = _preferred_operator_id(session, tg_user_id)
    hint = ""
    if preferred:
        hint = f"\nСейчас выбран: <b>{html.escape(_operator_name(preferred))}</b>."
    msg_id = _send_message(
        chat_id,
        f"<b>Какому фармеру создать заявку?</b>{hint}\nВыбор сохранится для следующих заявок.",
        reply_markup=_operator_choice_markup(),
    )
    _set_session(
        session,
        tg_user_id=tg_user_id,
        chat_id=chat_id,
        flow=flow,
        step="operator",
        draft=draft or {},
        prompt_message_id=msg_id,
    )


def _create_step_caption(step: str, draft: dict[str, Any]) -> str:
    if draft.get("editing"):
        return "<b>Изменить:</b>"
    pending: list[str] = []
    if draft.get("created_by_operator"):
        pending.append("on_behalf_requester")
    else:
        if not draft.get("tag"):
            pending.append("tag")
        if not draft.get("assigned_operator_tg_id") and len(_operator_ids()) > 1:
            pending.append("operator")
    if _is_sasha_draft(draft):
        pending.extend(["sasha_action", "sasha_kind"])
        if sasha_kind_needs_soc(draft.get("request_kind")):
            pending.append("sasha_soc")
        pending.append("ad_accounts_count")
        if step == "sasha_soc_manual":
            step = "sasha_soc"
    else:
        pending.extend(_CREATE_FORM_STEPS)
    try:
        idx = pending.index(step) + 1
    except ValueError:
        idx = 1
    return f"<b>Шаг {idx}/{len(pending)}.</b>"


def _is_editing(draft: dict[str, Any]) -> bool:
    return bool(draft.get("editing"))


def _edit_nav_rows(draft: dict[str, Any]) -> list[list[dict[str, str]]]:
    rows: list[list[dict[str, str]]] = []
    if _is_editing(draft):
        rows.append([{"text": "← К проверке", "callback_data": _CB_WIZ_EDIT_BACK}])
    rows.append([{"text": "✖ Отмена", "callback_data": _CB_WIZ_CANCEL}])
    return rows


def _confirm_markup(draft: dict[str, Any] | None = None) -> dict[str, Any]:
    d = draft or {}
    is_op_created = bool(d.get("created_by_operator"))
    if _is_sasha_draft(d):
        if is_op_created:
            top_row = [{"text": "Заказчик", "callback_data": "dr:wiz:edit:on_behalf_requester"}]
        else:
            top_row = [{"text": "Тэг", "callback_data": "dr:wiz:edit:tag"}]
            if len(_operator_ids()) >= 2:
                top_row.append({"text": "Фармер", "callback_data": "dr:wiz:edit:operator"})
        rows: list[list[dict[str, str]]] = [
            top_row,
            [
                {"text": "Тип", "callback_data": "dr:wiz:edit:sasha_kind"},
                {"text": "Кол-во", "callback_data": "dr:wiz:edit:ad_accounts_count"},
            ],
        ]
        if sasha_kind_needs_soc(d.get("request_kind")):
            rows.append([{"text": "Соц", "callback_data": "dr:wiz:edit:sasha_soc"}])
        rows.extend([
            [{"text": "✅ Отправить заявку", "callback_data": _CB_WIZ_CONFIRM}],
            [{"text": "✖ Отмена", "callback_data": _CB_WIZ_CANCEL}],
        ])
        return {"inline_keyboard": rows}

    if is_op_created:
        first_row = [{"text": "Заказчик", "callback_data": "dr:wiz:edit:on_behalf_requester"}]
    else:
        first_row = [
            {"text": "Тэг", "callback_data": "dr:wiz:edit:tag"},
            {"text": "Оператор", "callback_data": "dr:wiz:edit:operator"},
        ]
        if len(_operator_ids()) < 2:
            first_row = [{"text": "Тэг", "callback_data": "dr:wiz:edit:tag"}]
    rows = [
        first_row,
        [
            {"text": "Соц", "callback_data": "dr:wiz:edit:target_soc"},
            {"text": "БМ", "callback_data": "dr:wiz:edit:target_bm"},
        ],
        [
            {"text": "Вид аккаунта", "callback_data": "dr:wiz:edit:consumable_type"},
            {"text": "Кол-во", "callback_data": "dr:wiz:edit:ad_accounts_count"},
        ],
        [
            {"text": "TZ / валюта", "callback_data": "dr:wiz:edit:tz_currency"},
            {"text": "Приоритет", "callback_data": "dr:wiz:edit:priority"},
        ],
        [{"text": "✅ Отправить заявку", "callback_data": _CB_WIZ_CONFIRM}],
        [{"text": "✖ Отмена", "callback_data": _CB_WIZ_CANCEL}],
    ]
    return {"inline_keyboard": rows}


def _advance_create_step(
    session: Session,
    chat_id: str,
    tg_user_id: str,
    draft: dict[str, Any],
    next_step: str,
) -> None:
    if _is_editing(draft):
        draft.pop("editing", None)
        _prompt_create_step(session, chat_id, tg_user_id, "confirm", draft)
        return
    _prompt_create_step(session, chat_id, tg_user_id, next_step, draft)


def _prompt_create_step(session: Session, chat_id: str, tg_user_id: str, step: str, draft: dict[str, Any]) -> None:
    caption = _create_step_caption(step, draft)
    if step == "tag":
        extra = ""
        markup = None
        if _is_editing(draft):
            extra = "\nМожно вернуться к проверке без изменений."
            markup = {"inline_keyboard": _edit_nav_rows(draft)}
        msg_id = _send_message(
            chat_id,
            f"{caption} Укажите <b>тэг</b>.{extra}\n<i>(/cancel — отменить)</i>",
            reply_markup=markup,
        )
        _set_session(
            session,
            tg_user_id=tg_user_id,
            chat_id=chat_id,
            flow="create",
            step="tag",
            draft=draft,
            prompt_message_id=msg_id,
        )
        return
    if step == "operator":
        preferred = draft.get("assigned_operator_tg_id") or _preferred_operator_id(session, tg_user_id)
        hint = ""
        if preferred:
            hint = f"\nСейчас выбран: <b>{html.escape(_operator_name(preferred))}</b>."
        buttons = [
            [{"text": op["name"], "callback_data": f"dr:wiz:op:{op['id']}"}]
            for op in _operators()
        ]
        buttons.extend(_edit_nav_rows(draft) if _is_editing(draft) else [[{"text": "✖ Отмена", "callback_data": _CB_WIZ_CANCEL}]])
        msg_id = _send_message(
            chat_id,
            f"{caption} <b>Какому фармеру создать заявку?</b>{hint}",
            reply_markup={"inline_keyboard": buttons},
        )
        _set_session(
            session,
            tg_user_id=tg_user_id,
            chat_id=chat_id,
            flow="create",
            step="operator",
            draft=draft,
            prompt_message_id=msg_id,
        )
        return
    if step == "on_behalf_requester":
        buyers = _known_requesters(session, limit=30)
        if not buyers:
            _clear_session(session, tg_user_id)
            _send_message(
                chat_id,
                "Пока нет зарегистрированных заказчиков с тэгом.\n"
                "Попросите баера запустить бота (/start) и указать свой тэг.",
                reply_markup=_main_menu_markup(session, tg_user_id),
            )
            return
        buttons = []
        for b in buyers:
            label = f"{b['tag']} — {b['name']}" if b["name"] and b["name"] != b["tag"] else b["tag"]
            buttons.append([{"text": label[:60], "callback_data": f"dr:wiz:req:{b['tg_user_id']}"}])
        buttons.extend(_edit_nav_rows(draft) if _is_editing(draft) else [[{"text": "✖ Отмена", "callback_data": _CB_WIZ_CANCEL}]])
        msg_id = _send_message(
            chat_id,
            f"{caption} <b>Для какого заказчика (тэг) внести заявку?</b>\n"
            "Заявка будет отмечена как <b>созданная фармером (вне бота)</b>.",
            reply_markup={"inline_keyboard": buttons},
        )
        _set_session(
            session,
            tg_user_id=tg_user_id,
            chat_id=chat_id,
            flow="create",
            step="on_behalf_requester",
            draft=draft,
            prompt_message_id=msg_id,
        )
        return
    if step == "sasha_action":
        msg_id = _send_message(
            chat_id,
            f"{caption} Выберите действие для заявки (Саша):",
            reply_markup={"inline_keyboard": [
                [{"text": "📤 Выдача", "callback_data": "dr:wiz:s_act:issue"}],
                [{"text": "🔓 Разбан (в разработке)", "callback_data": "dr:wiz:s_act:unban"}],
                *_edit_nav_rows(draft),
            ]},
        )
    elif step == "sasha_kind":
        msg_id = _send_message(
            chat_id,
            f"{caption} Что нужно выдать?",
            reply_markup={"inline_keyboard": [
                [{"text": label, "callback_data": f"dr:wiz:s_kind:{key}"}]
                for key, label in SASHA_ISSUE_KINDS
            ] + _edit_nav_rows(draft)},
        )
    elif step == "sasha_soc":
        soc_owner_id = str(draft.get("on_behalf_requester_tg_id") or tg_user_id)
        socials = find_requester_socials(
            session,
            tg_user_id=soc_owner_id,
            tag=str(draft.get("tag") or ""),
            limit=20,
        )
        buttons: list[list[dict[str, str]]] = []
        if socials:
            for soc in socials:
                label = soc.name if not soc.bm_id else f"{soc.name} (БМ: {soc.bm_id})"
                buttons.append([{"text": label[:60], "callback_data": f"dr:wiz:s_soc:{soc.id}"}])
            text = f"{caption} Выберите <b>соц</b> из выданных ранее (или введите вручную):"
        else:
            text = (
                f"{caption} За вами пока не найдено выданных соцов.\n"
                f"Введите название соца вручную или переключитесь на выдачу <b>Соц</b>:"
            )
        buttons.append([{"text": "✏️ Ввести соц вручную", "callback_data": _CB_WIZ_SASHA_SOC_MANUAL}])
        buttons.append([{"text": "🆕 Запросить новый соц", "callback_data": "dr:wiz:s_kind:issue_soc"}])
        buttons.extend(_edit_nav_rows(draft))
        msg_id = _send_message(chat_id, text, reply_markup={"inline_keyboard": buttons})
    elif step == "sasha_soc_manual":
        msg_id = _send_message(
            chat_id,
            f"{caption} Введите название <b>соца</b>:\n<i>(/cancel — отменить)</i>",
            reply_markup={"inline_keyboard": _edit_nav_rows(draft)},
        )
    elif step == "target_soc":
        msg_id = _send_message(
            chat_id,
            f"{caption} Укажите <b>соц</b>, если он есть. Если нет — нужен новый:",
            reply_markup={"inline_keyboard": [
                [{"text": "🆕 Нет соца — нужен новый", "callback_data": _CB_WIZ_NEW_SOC}],
                *_edit_nav_rows(draft),
            ]},
        )
    elif step == "target_bm":
        msg_id = _send_message(
            chat_id,
            f"{caption} Укажите <b>БМ</b>, если он есть. Если нет — нужен новый:",
            reply_markup={"inline_keyboard": [
                [{"text": "🆕 Нет БМ — нужен новый", "callback_data": _CB_WIZ_NEW_BM}],
                *_edit_nav_rows(draft),
            ]},
        )
    elif step == "consumable_type":
        buttons = [
            [{"text": label, "callback_data": f"dr:wiz:cons:{key}"}]
            for key, label in CONSUMABLE_TYPES
        ]
        buttons.extend(_edit_nav_rows(draft))
        msg_id = _send_message(
            chat_id,
            f"{caption} Укажите <b>вид рабочего аккаунта</b>:",
            reply_markup={"inline_keyboard": buttons},
        )
    elif step == "ad_accounts_count":
        markup = {"inline_keyboard": _edit_nav_rows(draft)} if _is_editing(draft) else None
        count_label = sasha_quantity_label(draft.get("request_kind")) if _is_sasha_draft(draft) else "рабочих аккаунтов"
        msg_id = _send_message(
            chat_id,
            f"{caption} Введите <b>количество {count_label}</b> (целое число):",
            reply_markup=markup,
        )
    elif step == "tz_currency":
        msg_id = _send_message(
            chat_id,
            f"{caption} Укажите <b>тайм зону / валюту</b> (необязательно):",
            reply_markup={"inline_keyboard": [
                [{"text": "Пропустить →", "callback_data": _CB_WIZ_SKIP_TZ}],
                *_edit_nav_rows(draft),
            ]},
        )
    elif step == "priority":
        buttons = [
            [{"text": ("🔥 " if key == "urgent" else "") + label, "callback_data": f"dr:wiz:prio:{key}"}]
            for key, label in PRIORITIES
        ]
        buttons.extend(_edit_nav_rows(draft))
        msg_id = _send_message(
            chat_id,
            f"{caption} Выберите <b>приоритет</b>:",
            reply_markup={"inline_keyboard": buttons},
        )
    elif step == "confirm":
        draft.pop("editing", None)
        summary = "\n".join(
            ["<b>Проверьте заявку перед отправкой:</b>", "<i>Можно изменить любое поле кнопками ниже.</i>", ""]
            + format_creation_lines(draft)
        )
        msg_id = _send_message(
            chat_id,
            summary,
            reply_markup=_confirm_markup(draft),
        )
    else:
        return
    _set_session(
        session,
        tg_user_id=tg_user_id,
        chat_id=chat_id,
        flow="create",
        step=step,
        draft=draft,
        prompt_message_id=msg_id,
    )


def _start_create_flow(session: Session, chat_id: str, tg_user_id: str) -> None:
    draft: dict[str, Any] = {}
    tag = _profile_tag(session, tg_user_id)
    if tag:
        draft["tag"] = tag
    preferred = _preferred_operator_id(session, tg_user_id)
    if preferred:
        draft["assigned_operator_tg_id"] = preferred
        draft["assigned_operator_name"] = _operator_name(preferred)
    if not draft.get("tag"):
        _prompt_create_step(session, chat_id, tg_user_id, "tag", draft)
        return
    if not draft.get("assigned_operator_tg_id"):
        if len(_operator_ids()) > 1:
            _prompt_create_step(session, chat_id, tg_user_id, "operator", draft)
            return
        if len(_operator_ids()) == 1:
            only = _operator_ids()[0]
            draft["assigned_operator_tg_id"] = only
            draft["assigned_operator_name"] = _operator_name(only)
            _save_profile_operator(session, tg_user_id, only)
    _prompt_create_step(session, chat_id, tg_user_id, _first_form_step(draft), draft)


def _start_operator_create_flow(session: Session, chat_id: str, tg_user_id: str, user_name: str = "") -> None:
    if not _is_operator(tg_user_id):
        _send_message(chat_id, "Доступно только фармеру.")
        return
    op_name = _operator_name(tg_user_id) or user_name or tg_user_id
    draft: dict[str, Any] = {
        "created_by_operator": True,
        "created_by_operator_tg_id": tg_user_id,
        "created_by_operator_name": op_name,
        "assigned_operator_tg_id": tg_user_id,
        "assigned_operator_name": op_name,
    }
    _prompt_create_step(session, chat_id, tg_user_id, "on_behalf_requester", draft)


def _after_tag_saved(session: Session, chat_id: str, tg_user_id: str, flow: str, draft: dict[str, Any]) -> None:
    if flow == "onboard":
        _clear_session(session, tg_user_id)
        _send_message(chat_id, f"Тэг сохранён: <b>{html.escape(draft.get('tag') or '')}</b>.")
        _send_main_menu(session, chat_id, tg_user_id)
        return
    if flow == "change_tag":
        _clear_session(session, tg_user_id)
        _send_message(chat_id, f"Тэг обновлён: <b>{html.escape(draft.get('tag') or '')}</b>.")
        _send_main_menu(session, chat_id, tg_user_id)
        return
    if _is_editing(draft):
        _advance_create_step(session, chat_id, tg_user_id, draft, "confirm")
        return
    preferred = draft.get("assigned_operator_tg_id") or _preferred_operator_id(session, tg_user_id)
    if preferred:
        draft["assigned_operator_tg_id"] = preferred
        draft["assigned_operator_name"] = _operator_name(preferred)
        _prompt_create_step(session, chat_id, tg_user_id, _first_form_step(draft), draft)
        return
    if len(_operator_ids()) > 1:
        _prompt_create_step(session, chat_id, tg_user_id, "operator", draft)
        return
    if len(_operator_ids()) == 1:
        only = _operator_ids()[0]
        draft["assigned_operator_tg_id"] = only
        draft["assigned_operator_name"] = _operator_name(only)
        _save_profile_operator(session, tg_user_id, only)
    _prompt_create_step(session, chat_id, tg_user_id, _first_form_step(draft), draft)


def _after_operator_saved(
    session: Session,
    chat_id: str,
    tg_user_id: str,
    flow: str,
    draft: dict[str, Any],
    *,
    switched_flow: bool = False,
) -> None:
    if flow == "change_operator":
        _clear_session(session, tg_user_id)
        name = draft.get("assigned_operator_name") or _operator_name(draft.get("assigned_operator_tg_id"))
        _send_message(chat_id, f"Оператор сохранён: <b>{html.escape(str(name))}</b>.")
        _send_main_menu(session, chat_id, tg_user_id)
        return
    if switched_flow:
        draft.pop("editing", None)
        _prompt_create_step(session, chat_id, tg_user_id, _first_form_step(draft), draft)
        return
    _advance_create_step(session, chat_id, tg_user_id, draft, _first_form_step(draft))


def _first_complete_step(request_kind: str | None) -> str:
    kind = str(request_kind or "").strip()
    if kind == "issue_account":
        return "ad_account_id"
    if kind == "issue_soc":
        return "soc_names"
    if kind == "issue_bm":
        return "bm_ids"
    if kind == "issue_fan_page":
        return "fan_page_ids"
    return "soc_name"


def _prompt_complete_step(
    session: Session,
    chat_id: str,
    tg_user_id: str,
    req_id: int,
    step: str,
    draft: dict[str, Any],
    *,
    request_kind: str = "",
    total_accounts: int | None = None,
) -> None:
    kind = str(request_kind or draft.get("_request_kind") or "").strip()
    if kind:
        draft["_request_kind"] = kind
    if total_accounts is not None:
        draft["_total_accounts"] = max(1, int(total_accounts))
    if kind in ("issue_account", "issue_setup") and step in ("ad_account_id", "ad_account_card"):
        total = max(1, int(draft.get("_total_accounts") or 1))
        pairs = draft.get("ad_account_cards") if isinstance(draft.get("ad_account_cards"), list) else []
        idx = len(pairs) + 1
        if step == "ad_account_id":
            text = (
                f"<b>Завершение заявки #{req_id} (кабинет {idx}/{total} — ID).</b>\n"
                f"Введите <b>ID кабинета #{idx}</b>:\n"
                "<i>(/cancel — прервать)</i>"
            )
        else:
            cur_id = html.escape(str(draft.get("current_account_id") or ""))
            text = (
                f"<b>Завершение заявки #{req_id} (кабинет {idx}/{total} — карта).</b>\n"
                f"Введите <b>номер карты</b> (13–19 цифр), привязанной к кабинету <code>{cur_id}</code>:\n"
                "<i>(/cancel — прервать)</i>"
            )
    elif kind == "issue_soc":
        if step != "soc_names":
            return
        text = (
            f"<b>Завершение заявки #{req_id}.</b>\n"
            "Введите <b>названия выданных соцов</b> (через запятую или с новой строки):\n"
            "<i>(/cancel — прервать)</i>"
        )
    elif kind == "issue_bm":
        if step != "bm_ids":
            return
        text = (
            f"<b>Завершение заявки #{req_id}.</b>\n"
            "Введите <b>ID выданных БМ</b> (через запятую или с новой строки):\n"
            "<i>(/cancel — прервать)</i>"
        )
    elif kind == "issue_fan_page":
        if step != "fan_page_ids":
            return
        text = (
            f"<b>Завершение заявки #{req_id}.</b>\n"
            "Введите <b>названия или ID фан пейджей</b> (через запятую или с новой строки):\n"
            "<i>(/cancel — прервать)</i>"
        )
    elif kind == "issue_setup":
        if step == "soc_name":
            text = f"<b>Завершение заявки #{req_id} (1/3 — соц).</b>\nВведите <b>название соца</b>:\n<i>(/cancel — прервать)</i>"
        elif step == "bm_id":
            text = f"<b>Завершение заявки #{req_id} (2/3 — БМ).</b>\nВведите <b>ID бизнес-менеджера (БМ)</b>:\n<i>(/cancel — прервать)</i>"
        else:
            return
    else:
        if step == "soc_name":
            text = f"<b>Завершение заявки #{req_id} (1/3).</b>\nВведите <b>название соца</b>:\n<i>(/cancel — прервать)</i>"
        elif step == "ad_account_ids":
            text = f"<b>Завершение заявки #{req_id} (2/3).</b>\nВведите <b>ID рабочих аккаунтов</b>:"
        elif step == "cost":
            cur = html.escape(settings.FARM_REQUESTS_COST_CURRENCY)
            text = f"<b>Завершение заявки #{req_id} (3/3).</b>\nВведите <b>Cost</b> ({cur}, например 150 или 12,5):"
        else:
            return
    msg_id = _send_message(
        chat_id,
        text,
        reply_markup={"inline_keyboard": [[{"text": "✖ Прервать завершение", "callback_data": _CB_WIZ_CANCEL}]]},
    )
    _set_session(
        session,
        tg_user_id=tg_user_id,
        chat_id=chat_id,
        flow="complete",
        step=step,
        target_request_id=req_id,
        draft=draft,
        prompt_message_id=msg_id,
    )


def _list_requests_message(session: Session, chat_id: str, *, tg_user_id: str, active_only: bool) -> None:
    queue_key = settings.FARM_REQUESTS_QUEUE_KEY
    stmt = select(FarmRequest).where(FarmRequest.queue_key == queue_key)
    if active_only:
        stmt = stmt.where(FarmRequest.status.in_(_OPEN_STATUSES)).order_by(FarmRequest.created_at.asc())
        rows = [
            req for req in session.scalars(stmt)
            if _can_operate_request(req, tg_user_id)
        ][:10]
    else:
        stmt = stmt.where(FarmRequest.requester_tg_id == tg_user_id).order_by(FarmRequest.created_at.desc()).limit(10)
        rows = list(session.scalars(stmt))
    if not rows:
        _send_message(
            chat_id,
            "Активных заявок нет." if active_only else "У вас пока нет заявок.",
            reply_markup=_main_menu_markup(session, tg_user_id),
        )
        return
    if active_only:
        for req in rows:
            _send_message(
                chat_id,
                format_request_card(req, for_operator=True),
                reply_markup=_operator_markup(req),
            )
        return
    lines = ["<b>Ваши последние заявки:</b>", ""]
    for req in rows:
        prio = " 🔥" if req.priority == "urgent" else ""
        cost_part = f" · {html.escape(format_cost(req.cost, settings.FARM_REQUESTS_COST_CURRENCY))}" if req.cost is not None else ""
        kind_part = (
            request_kind_label(req.request_kind)
            if is_sasha_request_kind(req.request_kind)
            else consumable_label(req.consumable_type)
        )
        off_bot = " · вне бота" if (req.creation_data_json or {}).get("created_by_operator") else ""
        lines.append(
            f"{_status_emoji(req.status)} <b>#{req.id}</b>{prio} · {html.escape(req.tag)} · "
            f"{html.escape(kind_part)} ({req.ad_accounts_count} акк.){cost_part}{off_bot} — "
            f"{html.escape(status_label(req.status))}"
        )
    _send_message(chat_id, "\n".join(lines), reply_markup=_main_menu_markup(session, tg_user_id))


def _maybe_onboard(session: Session, chat_id: str, tg_user_id: str) -> bool:
    if _is_operator(tg_user_id):
        return False
    if _profile_tag(session, tg_user_id):
        return False
    _prompt_tag(
        session,
        chat_id,
        tg_user_id,
        flow="onboard",
        intro="Добро пожаловать. Перед началом работы нужно указать тэг.",
    )
    return True


# ── Update handlers ───────────────────────────────────────────────────────────

def _delivery_targets(req: FarmRequest) -> list[str]:
    assigned = assigned_operator_id(req)
    if assigned:
        return [assigned]
    return _operator_ids()


def _finish_creation(session: Session, wiz: FarmRequestTgSession, user_name: str) -> None:
    draft = dict(wiz.draft_json or {})
    is_op_created = bool(draft.get("created_by_operator")) and _is_operator(wiz.tg_user_id)
    if is_op_created:
        target_uid = str(draft.get("on_behalf_requester_tg_id") or "").strip()
        buyers = {b["tg_user_id"]: b for b in _known_requesters(session, limit=200)}
        buyer = buyers.get(target_uid)
        if buyer is None:
            _send_message(wiz.chat_id, "Выбранный заказчик не найден. Попробуйте выбрать его заново.")
            _clear_session(session, wiz.tg_user_id)
            return
        draft["tag"] = buyer["tag"]
        draft["on_behalf_requester_tg_id"] = buyer["tg_user_id"]
        draft["on_behalf_requester_name"] = buyer["name"]
        req_tg_id = buyer["tg_user_id"]
        req_chat_id = buyer["chat_id"]
        req_name = buyer["name"]
        auto_take = True
    else:
        req_tg_id = wiz.tg_user_id
        req_chat_id = wiz.chat_id
        req_name = user_name
        auto_take = False

    try:
        req = create_request(
            session,
            queue_key=settings.FARM_REQUESTS_QUEUE_KEY,
            requester_tg_id=req_tg_id,
            requester_tg_chat_id=req_chat_id,
            requester_name=req_name,
            creation_data=draft,
            auto_take=auto_take,
        )
    except ValueError as exc:
        _send_message(wiz.chat_id, f"Не удалось создать заявку: {html.escape(str(exc))}")
        _clear_session(session, wiz.tg_user_id)
        return

    _clear_session(session, wiz.tg_user_id)

    req_msg_id = _send_message(
        req.requester_tg_chat_id,
        format_request_card(req, for_operator=False),
        reply_markup=_requester_markup(req),
    )
    if req_msg_id is not None:
        req.requester_tg_message_id = req_msg_id

    if is_op_created:
        op_msg_id = _send_message(
            wiz.chat_id,
            format_request_card(req, for_operator=True),
            reply_markup=_operator_markup(req),
        )
        if op_msg_id is not None:
            req.operator_tg_chat_id = wiz.chat_id
            req.operator_tg_message_id = op_msg_id
            data = dict(req.creation_data_json or {})
            data["_operator_cards"] = {wiz.chat_id: op_msg_id}
            req.creation_data_json = data
        session.commit()
        return

    op_ids = _delivery_targets(req)
    if op_ids:
        sent_cards: dict[str, int] = {}
        op_text = format_request_card(req, for_operator=True)
        op_markup = _operator_markup(req)
        for op_chat_id in op_ids:
            op_msg_id = _send_message(op_chat_id, op_text, reply_markup=op_markup)
            if op_msg_id is not None:
                sent_cards[op_chat_id] = op_msg_id
                if req.operator_tg_chat_id is None:
                    req.operator_tg_chat_id = op_chat_id
                    req.operator_tg_message_id = op_msg_id
        if sent_cards:
            data = dict(req.creation_data_json or {})
            data["_operator_cards"] = sent_cards
            req.creation_data_json = data
    else:
        log.warning("Farm requests operator IDs are not set; request #%s was not delivered to an operator", req.id)
    session.commit()


def _finish_cancellation(session: Session, req_id: int, actor_tg_id: str, reason: str, chat_id: str) -> None:
    is_op = _is_operator(actor_tg_id)
    try:
        req = cancel_request(session, req_id, actor_tg_id=actor_tg_id, is_operator=is_op, reason=reason)
    except ValueError as exc:
        _send_message(chat_id, html.escape(str(exc)))
        return
    _sync_cards(req)
    esc = html.escape
    reason_line = f"\nПричина: {esc(req.cancel_reason)}" if req.cancel_reason else ""
    if is_op:
        if req.requester_tg_chat_id:
            _send_message(req.requester_tg_chat_id, f"❌ Заявка <b>#{req.id}</b> отменена оператором.{reason_line}")
    else:
        for op_chat_id in _operator_cards(req).keys() or _delivery_targets(req):
            _send_message(op_chat_id, f"❌ Заявка <b>#{req.id}</b> отменена автором.{reason_line}")


def _finish_completion_in_chat(
    session: Session,
    *,
    req_id: int,
    tg_user_id: str,
    chat_id: str,
    user_obj: dict[str, Any],
    draft: dict[str, Any],
) -> None:
    try:
        req = complete_request(
            session,
            req_id,
            operator_tg_id=tg_user_id,
            operator_name=_tg_user_name(user_obj),
            completion_data=draft,
        )
    except ValueError as exc:
        _clear_session(session, tg_user_id)
        _send_message(chat_id, html.escape(str(exc)))
        return
    _clear_session(session, tg_user_id)
    if is_sasha_request_kind(req.request_kind) and nocodb_sync.push_enabled():
        try:
            nocodb_sync.push_request_accounts(req.id, db=session)
        except Exception:
            log.exception("NocoDB push failed for request #%s", req.id)
    _sync_cards(req)
    if req.requester_tg_chat_id:
        summary = "\n".join(
            [f"✅ Заявка <b>#{req.id}</b> выполнена!", ""]
            + format_completion_lines(
                req.completion_data_json,
                currency=settings.FARM_REQUESTS_COST_CURRENCY,
                request_kind=req.request_kind or "",
                include_result=False,
            )
        )
        _send_message(req.requester_tg_chat_id, summary)
        result_text = str((req.completion_data_json or {}).get("result") or "").strip()
        if result_text:
            _send_message(
                req.requester_tg_chat_id,
                f"<b>Результат по заявке #{req.id}:</b>\n{html.escape(result_text)}",
            )
    _send_message(chat_id, f"✅ Заявка <b>#{req.id}</b> завершена.")


def _handle_text_message(session: Session, message: dict[str, Any]) -> None:
    chat_id = str((message.get("chat") or {}).get("id") or "")
    user_obj = message.get("from") or {}
    tg_user_id = str(user_obj.get("id") or chat_id)
    text = (message.get("text") or "").strip()
    if not chat_id or not text:
        return

    if text.startswith("/"):
        cmd = text.split()[0].split("@", 1)[0].lower()
        if cmd in ("/start", "/menu"):
            _clear_session(session, tg_user_id)
            if _maybe_onboard(session, chat_id, tg_user_id):
                return
            _send_main_menu(session, chat_id, tg_user_id)
            return
        if cmd == "/new":
            _start_create_flow(session, chat_id, tg_user_id)
            return
        if cmd == "/cancel":
            _clear_session(session, tg_user_id)
            _send_message(chat_id, "Действие отменено.", reply_markup=_main_menu_markup(session, tg_user_id))
            return
        if cmd == "/my":
            _list_requests_message(session, chat_id, tg_user_id=tg_user_id, active_only=False)
            return
        if cmd == "/active" and _is_operator(tg_user_id):
            _list_requests_message(session, chat_id, tg_user_id=tg_user_id, active_only=True)
            return

    wiz = session.get(FarmRequestTgSession, tg_user_id)
    if wiz is None:
        if _maybe_onboard(session, chat_id, tg_user_id):
            return
        _send_main_menu(session, chat_id, tg_user_id)
        return

    draft = dict(wiz.draft_json or {})

    if wiz.flow in ("onboard", "change_tag") or (wiz.flow == "create" and wiz.step == "tag"):
        if wiz.step != "tag":
            _send_message(chat_id, "Пожалуйста, используйте кнопки выше или /cancel для отмены.")
            return
        try:
            tag = validate_tag(text)
        except ValueError as exc:
            _send_message(chat_id, html.escape(str(exc)))
            return
        _save_profile_tag(session, tg_user_id, tag)
        draft["tag"] = tag
        _after_tag_saved(session, chat_id, tg_user_id, wiz.flow, draft)
        return

    if wiz.flow == "create":
        if wiz.step in ("sasha_soc", "sasha_soc_manual"):
            try:
                target_soc = validate_soc_name(text)
            except ValueError as exc:
                _send_message(chat_id, html.escape(str(exc)))
                return
            draft["target_soc"] = target_soc
            draft["needs_new_soc"] = False
            draft.pop("social_account_id", None)
            draft.pop("bm_id", None)
            _advance_create_step(session, chat_id, tg_user_id, draft, "ad_accounts_count")
        elif wiz.step == "target_soc":
            try:
                target_soc, needs_new = validate_target_soc(text, needs_new_soc=False)
            except ValueError as exc:
                _send_message(chat_id, html.escape(str(exc)))
                return
            draft["target_soc"] = target_soc
            draft["needs_new_soc"] = needs_new
            _advance_create_step(session, chat_id, tg_user_id, draft, "target_bm")
        elif wiz.step == "target_bm":
            try:
                target_bm, needs_new = validate_target_bm(text, needs_new_bm=False)
            except ValueError as exc:
                _send_message(chat_id, html.escape(str(exc)))
                return
            draft["target_bm"] = target_bm
            draft["needs_new_bm"] = needs_new
            _advance_create_step(session, chat_id, tg_user_id, draft, "consumable_type")
        elif wiz.step == "ad_accounts_count":
            try:
                qty_label = sasha_quantity_label(draft.get("request_kind")) if _is_sasha_draft(draft) else "рабочих аккаунтов"
                draft["ad_accounts_count"] = validate_ad_accounts_count(text, label=qty_label)
            except ValueError as exc:
                _send_message(chat_id, html.escape(str(exc)))
                return
            next_step = "confirm" if _is_sasha_draft(draft) else "tz_currency"
            _advance_create_step(session, chat_id, tg_user_id, draft, next_step)
        elif wiz.step == "tz_currency":
            try:
                draft["tz_currency"] = validate_tz_currency(text)
            except ValueError as exc:
                _send_message(chat_id, html.escape(str(exc)))
                return
            _advance_create_step(session, chat_id, tg_user_id, draft, "priority")
        else:
            _send_message(chat_id, "Пожалуйста, используйте кнопки выше или /cancel для отмены.")
        return

    if wiz.flow == "complete" and wiz.target_request_id is not None:
        if not _is_operator(tg_user_id):
            _clear_session(session, tg_user_id)
            _send_message(chat_id, "Завершать заявки может только оператор.")
            return
        req_id = wiz.target_request_id
        req = session.get(FarmRequest, req_id)
        if req is None or not _can_operate_request(req, tg_user_id):
            _clear_session(session, tg_user_id)
            _send_message(chat_id, "Эта заявка назначена другому оператору.")
            return
        kind = str(req.request_kind or draft.get("_request_kind") or "").strip()
        if kind == "issue_soc":
            if wiz.step == "soc_names":
                try:
                    joined, names = validate_issued_values(text, "Названия соцов")
                    draft["soc_names"] = names
                    draft["soc_names_text"] = joined
                    draft["soc_name"] = names[0]
                except ValueError as exc:
                    _send_message(chat_id, html.escape(str(exc)))
                    return
                _finish_completion_in_chat(
                    session, req_id=req_id, tg_user_id=tg_user_id, chat_id=chat_id, user_obj=user_obj, draft=draft,
                )
            return
        if kind == "issue_bm":
            if wiz.step == "bm_ids":
                try:
                    joined, bm_ids = validate_issued_values(text, "ID БМ")
                    draft["bm_ids"] = bm_ids
                    draft["bm_ids_text"] = joined
                    draft["bm_id"] = bm_ids[0]
                except ValueError as exc:
                    _send_message(chat_id, html.escape(str(exc)))
                    return
                _finish_completion_in_chat(
                    session, req_id=req_id, tg_user_id=tg_user_id, chat_id=chat_id, user_obj=user_obj, draft=draft,
                )
            return
        if kind == "issue_fan_page":
            if wiz.step == "fan_page_ids":
                try:
                    joined, pages = validate_issued_values(text, "Фан пейдж")
                    draft["fan_page_ids"] = pages
                    draft["fan_page_ids_text"] = joined
                except ValueError as exc:
                    _send_message(chat_id, html.escape(str(exc)))
                    return
                _finish_completion_in_chat(
                    session, req_id=req_id, tg_user_id=tg_user_id, chat_id=chat_id, user_obj=user_obj, draft=draft,
                )
            return
        if kind == "issue_setup" and wiz.step in ("soc_name", "bm_id"):
            if wiz.step == "soc_name":
                try:
                    draft["soc_name"] = validate_soc_name(text)
                except ValueError as exc:
                    _send_message(chat_id, html.escape(str(exc)))
                    return
                _prompt_complete_step(session, chat_id, tg_user_id, req_id, "bm_id", draft, request_kind=kind)
            else:
                try:
                    draft["bm_id"] = validate_bm_id(text)
                except ValueError as exc:
                    _send_message(chat_id, html.escape(str(exc)))
                    return
                total = max(1, int(req.ad_accounts_count or draft.get("_total_accounts") or 1))
                _prompt_complete_step(
                    session, chat_id, tg_user_id, req_id, "ad_account_id", draft,
                    request_kind=kind, total_accounts=total,
                )
            return
        if kind in ("issue_account", "issue_setup"):
            total = max(1, int(req.ad_accounts_count or draft.get("_total_accounts") or 1))
            draft["_total_accounts"] = total
            if wiz.step == "ad_account_id":
                try:
                    acct_id = validate_single_ad_account_id(text)
                except ValueError as exc:
                    _send_message(chat_id, html.escape(str(exc)))
                    return
                pairs = list(draft.get("ad_account_cards") or [])
                existing_ids = {
                    str(p.get("account_id") or "").strip().lower()
                    for p in pairs
                    if isinstance(p, dict)
                }
                if acct_id.lower() in existing_ids:
                    _send_message(chat_id, f"ID кабинета <b>{html.escape(acct_id)}</b> уже указан. Введите другой ID.")
                    return
                draft["current_account_id"] = acct_id
                _prompt_complete_step(
                    session, chat_id, tg_user_id, req_id, "ad_account_card", draft,
                    request_kind=kind, total_accounts=total,
                )
            elif wiz.step == "ad_account_card":
                current_id = str(draft.get("current_account_id") or "").strip()
                if not current_id:
                    _prompt_complete_step(
                        session, chat_id, tg_user_id, req_id, "ad_account_id", draft,
                        request_kind=kind, total_accounts=total,
                    )
                    return
                try:
                    card_number = validate_card_number(text)
                except ValueError as exc:
                    _send_message(chat_id, html.escape(str(exc)))
                    return
                pairs = list(draft.get("ad_account_cards") or [])
                pairs.append({"account_id": current_id, "card_number": card_number})
                draft["ad_account_cards"] = pairs
                draft.pop("current_account_id", None)
                if len(pairs) < total:
                    _prompt_complete_step(
                        session, chat_id, tg_user_id, req_id, "ad_account_id", draft,
                        request_kind=kind, total_accounts=total,
                    )
                    return
                ids_list = [str(p["account_id"]) for p in pairs]
                draft["ad_account_ids"] = ", ".join(ids_list)
                draft["ad_account_ids_list"] = ids_list
                _finish_completion_in_chat(
                    session, req_id=req_id, tg_user_id=tg_user_id, chat_id=chat_id, user_obj=user_obj, draft=draft,
                )
            return

        if wiz.step == "soc_name":
            try:
                draft["soc_name"] = validate_soc_name(text)
            except ValueError as exc:
                _send_message(chat_id, html.escape(str(exc)))
                return
            _prompt_complete_step(session, chat_id, tg_user_id, req_id, "ad_account_ids", draft, request_kind=kind)
        elif wiz.step == "ad_account_ids":
            try:
                draft["ad_account_ids"] = validate_ad_account_ids(text)
            except ValueError as exc:
                _send_message(chat_id, html.escape(str(exc)))
                return
            _prompt_complete_step(session, chat_id, tg_user_id, req_id, "cost", draft, request_kind=kind)
        elif wiz.step == "cost":
            try:
                draft["cost"] = validate_cost(text)
            except ValueError as exc:
                _send_message(chat_id, html.escape(str(exc)))
                return
            _finish_completion_in_chat(
                session, req_id=req_id, tg_user_id=tg_user_id, chat_id=chat_id, user_obj=user_obj, draft=draft,
            )
        return

    if wiz.flow == "cancel" and wiz.target_request_id is not None:
        req_id = wiz.target_request_id
        _clear_session(session, tg_user_id)
        _finish_cancellation(session, req_id, tg_user_id, text, chat_id)


def _get_or_create_personal_share_link(
    session: Session,
    tg_user_id: str,
    requester_name: str,
) -> RequestShareLink:
    now = utcnow()
    existing = list(
        session.scalars(
            select(RequestShareLink)
            .where(
                RequestShareLink.queue_key == settings.FARM_REQUESTS_QUEUE_KEY,
                RequestShareLink.requester_tg_id == tg_user_id,
                RequestShareLink.revoked_at.is_(None),
            )
            .order_by(RequestShareLink.id.desc())
        )
    )
    for row in existing:
        if row.token_raw and (not row.expires_at or parse_ts(row.expires_at) > now):
            return row

    raw_token, token_hash = new_token()
    clean_name = (requester_name or "").strip()[:150] or tg_user_id
    link = RequestShareLink(
        queue_key=settings.FARM_REQUESTS_QUEUE_KEY,
        requester_tg_id=tg_user_id,
        label=f"Личная статистика: {clean_name}"[:200],
        token_hash=token_hash,
        token_raw=raw_token,
        expires_at=None,
    )
    session.add(link)
    session.commit()
    session.refresh(link)
    return link


def _handle_callback(session: Session, cb: dict[str, Any]) -> None:
    cb_id = str(cb.get("id") or "")
    data = str(cb.get("data") or "")
    user_obj = cb.get("from") or {}
    tg_user_id = str(user_obj.get("id") or "")
    user_name = _tg_user_name(user_obj)
    msg = cb.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id") or tg_user_id)
    clicked_msg_id = int(msg["message_id"]) if msg.get("message_id") is not None else None

    if data == _CB_MENU_CREATE:
        _answer_callback(cb_id)
        _start_create_flow(session, chat_id, tg_user_id)
        return

    if data == _CB_MENU_CREATE_FOR_BUYER:
        if not _is_operator(tg_user_id):
            _answer_callback(cb_id, "Доступно только фармеру.", show_alert=True)
            return
        _answer_callback(cb_id)
        _start_operator_create_flow(session, chat_id, tg_user_id, user_name)
        return

    if data == _CB_MENU_MINE:
        _answer_callback(cb_id)
        _list_requests_message(session, chat_id, tg_user_id=tg_user_id, active_only=False)
        return

    if data == _CB_MENU_MY_STATS:
        base_url = (settings.BASE_URL or "").strip().rstrip("/")
        if not base_url:
            _answer_callback(cb_id, "Веб-ссылка пока не настроена (BASE_URL).", show_alert=True)
            return
        _answer_callback(cb_id)
        link = _get_or_create_personal_share_link(session, tg_user_id, user_name)
        url = f"{base_url}/s/requests/{link.token_raw}"
        _send_message(
            chat_id,
            "<b>Ваша личная статистика фарм-заявок</b>\n"
            "По этой ссылке видны только ваши заявки, их стоимость, выданные кабинеты и спенд баера:\n"
            f'<a href="{html.escape(url, quote=True)}">{html.escape(url)}</a>\n\n'
            "<i>Не пересылайте ссылку другим — она открывает доступ только к вашим данным.</i>",
            reply_markup=_main_menu_markup(session, tg_user_id),
        )
        return

    if data == _CB_MENU_ACTIVE:
        if not _is_operator(tg_user_id):
            _answer_callback(cb_id, "Доступно только оператору.", show_alert=True)
            return
        _answer_callback(cb_id)
        _list_requests_message(session, chat_id, tg_user_id=tg_user_id, active_only=True)
        return

    if data == _CB_MENU_CHANGE_TAG:
        _answer_callback(cb_id)
        _prompt_tag(session, chat_id, tg_user_id, flow="change_tag")
        return

    if data == _CB_MENU_CHANGE_OP:
        if len(_operator_ids()) < 2:
            _answer_callback(cb_id, "Сейчас доступен только один оператор.", show_alert=True)
            return
        _answer_callback(cb_id)
        _prompt_operator_choice(session, chat_id, tg_user_id, flow="change_operator")
        return

    if data == _CB_WIZ_CANCEL:
        _clear_session(session, tg_user_id)
        _answer_callback(cb_id, "Отменено")
        _send_message(chat_id, "Действие отменено.", reply_markup=_main_menu_markup(session, tg_user_id))
        return

    # Creation wizard callbacks
    if data.startswith("dr:wiz:"):
        wiz = session.get(FarmRequestTgSession, tg_user_id)
        if wiz is None:
            _answer_callback(cb_id, "Сессия истекла. Начните заново: /start", show_alert=True)
            return
        draft = dict(wiz.draft_json or {})

        if data == _CB_WIZ_EDIT_BACK and wiz.flow == "create" and _is_editing(draft):
            draft.pop("editing", None)
            _answer_callback(cb_id)
            _prompt_create_step(session, chat_id, tg_user_id, "confirm", draft)
            return
        if data.startswith("dr:wiz:edit:") and wiz.flow == "create" and wiz.step == "confirm":
            field = data.split(":", 3)[3]
            if field not in _EDITABLE_STEPS:
                _answer_callback(cb_id, "Это поле нельзя изменить.", show_alert=True)
                return
            if field == "operator" and len(_operator_ids()) < 2:
                _answer_callback(cb_id, "Сейчас доступен только один оператор.", show_alert=True)
                return
            draft["editing"] = True
            _answer_callback(cb_id)
            _prompt_create_step(session, chat_id, tg_user_id, field, draft)
            return
        if data.startswith("dr:wiz:req:") and wiz.flow == "create" and wiz.step == "on_behalf_requester":
            if not draft.get("created_by_operator") or not _is_operator(tg_user_id):
                _answer_callback(cb_id, "Доступно только фармеру.", show_alert=True)
                return
            chosen_uid = data.split(":", 3)[3]
            buyers = {b["tg_user_id"]: b for b in _known_requesters(session, limit=200)}
            buyer = buyers.get(chosen_uid)
            if buyer is None:
                _answer_callback(cb_id, "Заказчик не найден.", show_alert=True)
                return
            changed_buyer = str(draft.get("on_behalf_requester_tg_id") or "") != buyer["tg_user_id"]
            draft["on_behalf_requester_tg_id"] = buyer["tg_user_id"]
            draft["on_behalf_requester_name"] = buyer["name"]
            draft["tag"] = buyer["tag"]
            if changed_buyer:
                draft.pop("social_account_id", None)
                if sasha_kind_needs_soc(draft.get("request_kind")):
                    draft["target_soc"] = ""
                    draft.pop("bm_id", None)
            _answer_callback(cb_id)
            if changed_buyer and _is_editing(draft) and sasha_kind_needs_soc(draft.get("request_kind")):
                draft.pop("editing", None)
                _prompt_create_step(session, chat_id, tg_user_id, "sasha_soc", draft)
                return
            _advance_create_step(session, chat_id, tg_user_id, draft, _first_form_step(draft))
            return
        if data.startswith("dr:wiz:op:") and wiz.step == "operator" and wiz.flow in ("create", "change_operator"):
            op_id = data.split(":", 3)[3]
            if op_id not in _operator_ids():
                _answer_callback(cb_id, "Неизвестный оператор.", show_alert=True)
                return
            old_op = str(draft.get("assigned_operator_tg_id") or "")
            switched_flow = (
                wiz.flow == "create"
                and _is_editing(draft)
                and _is_sasha_operator(old_op) != _is_sasha_operator(op_id)
            )
            if switched_flow:
                draft = {"tag": draft.get("tag") or ""}
            draft["assigned_operator_tg_id"] = op_id
            draft["assigned_operator_name"] = _operator_name(op_id)
            _save_profile_operator(session, tg_user_id, op_id)
            _answer_callback(cb_id)
            _after_operator_saved(session, chat_id, tg_user_id, wiz.flow, draft, switched_flow=switched_flow)
            return
        if data == "dr:wiz:s_act:unban" and wiz.flow == "create" and wiz.step == "sasha_action":
            _answer_callback(cb_id, "Раздел «Разбан» пока в разработке.", show_alert=True)
            _send_message(
                chat_id,
                "🔓 Ветка <b>Разбан</b> сейчас в разработке и скоро будет доступна.\n"
                "Пока можно оформить заявку на <b>Выдачу</b>.",
                reply_markup={"inline_keyboard": [
                    [{"text": "📤 Выдача", "callback_data": "dr:wiz:s_act:issue"}],
                    [{"text": "✖ Отмена", "callback_data": _CB_WIZ_CANCEL}],
                ]},
            )
            return
        if data == "dr:wiz:s_act:issue" and wiz.flow == "create" and wiz.step == "sasha_action":
            _answer_callback(cb_id)
            _prompt_create_step(session, chat_id, tg_user_id, "sasha_kind", draft)
            return
        if data.startswith("dr:wiz:s_kind:") and wiz.flow == "create" and wiz.step in ("sasha_kind", "sasha_soc", "sasha_soc_manual"):
            kind = data.split(":", 3)[3]
            if kind not in SASHA_NEW_ISSUE_KIND_KEYS:
                _answer_callback(cb_id, "Неизвестный тип выдачи.", show_alert=True)
                return
            draft["request_kind"] = kind
            draft["needs_new_soc"] = kind == "issue_soc"
            draft["needs_new_bm"] = kind == "issue_bm"
            _answer_callback(cb_id)
            if sasha_kind_needs_soc(kind):
                if not _is_editing(draft) or not draft.get("target_soc"):
                    draft.pop("editing", None)
                    _prompt_create_step(session, chat_id, tg_user_id, "sasha_soc", draft)
                else:
                    _advance_create_step(session, chat_id, tg_user_id, draft, "sasha_soc")
            else:
                draft["target_soc"] = ""
                draft["target_bm"] = ""
                draft.pop("bm_id", None)
                draft.pop("social_account_id", None)
                _advance_create_step(session, chat_id, tg_user_id, draft, "ad_accounts_count")
            return
        if data == _CB_WIZ_SASHA_SOC_MANUAL and wiz.flow == "create" and wiz.step == "sasha_soc":
            _answer_callback(cb_id)
            _prompt_create_step(session, chat_id, tg_user_id, "sasha_soc_manual", draft)
            return
        if data.startswith("dr:wiz:s_soc:") and wiz.flow == "create" and wiz.step == "sasha_soc":
            raw_soc_id = data.split(":", 3)[3]
            soc = session.get(FarmSocialAccount, int(raw_soc_id)) if raw_soc_id.isdigit() else None
            soc_owner_id = str(draft.get("on_behalf_requester_tg_id") or tg_user_id)
            allowed_ids = {
                s.id for s in find_requester_socials(session, tg_user_id=soc_owner_id, tag=str(draft.get("tag") or ""), limit=50)
            }
            if soc is None or soc.id not in allowed_ids:
                _answer_callback(cb_id, "Соц не найден.", show_alert=True)
                return
            draft["social_account_id"] = soc.id
            draft["target_soc"] = soc.name
            draft["needs_new_soc"] = False
            if soc.bm_id:
                draft["bm_id"] = soc.bm_id
                draft["target_bm"] = soc.bm_id
            else:
                draft.pop("bm_id", None)
            _answer_callback(cb_id)
            _advance_create_step(session, chat_id, tg_user_id, draft, "ad_accounts_count")
            return
        if data == _CB_WIZ_NEW_SOC and wiz.flow == "create" and wiz.step == "target_soc":
            draft["target_soc"] = ""
            draft["needs_new_soc"] = True
            _answer_callback(cb_id)
            _advance_create_step(session, chat_id, tg_user_id, draft, "target_bm")
            return
        if data == _CB_WIZ_NEW_BM and wiz.flow == "create" and wiz.step == "target_bm":
            draft["target_bm"] = ""
            draft["needs_new_bm"] = True
            _answer_callback(cb_id)
            _advance_create_step(session, chat_id, tg_user_id, draft, "consumable_type")
            return
        if data.startswith("dr:wiz:cons:") and wiz.flow == "create" and wiz.step == "consumable_type":
            key = data.split(":", 3)[3]
            draft["consumable_type"] = key
            _answer_callback(cb_id)
            _advance_create_step(session, chat_id, tg_user_id, draft, "ad_accounts_count")
            return
        if data == _CB_WIZ_SKIP_TZ and wiz.flow == "create" and wiz.step == "tz_currency":
            draft["tz_currency"] = ""
            _answer_callback(cb_id)
            _advance_create_step(session, chat_id, tg_user_id, draft, "priority")
            return
        if data.startswith("dr:wiz:prio:") and wiz.flow == "create" and wiz.step == "priority":
            key = data.split(":", 3)[3]
            draft["priority"] = key
            _answer_callback(cb_id)
            _advance_create_step(session, chat_id, tg_user_id, draft, "confirm")
            return
        if data == _CB_WIZ_CONFIRM and wiz.flow == "create" and wiz.step == "confirm":
            _answer_callback(cb_id, "Отправляем…")
            _finish_creation(session, wiz, user_name)
            return
        if data == _CB_WIZ_SKIP_CANCEL_REASON and wiz.flow == "cancel" and wiz.target_request_id is not None:
            req_id = wiz.target_request_id
            _clear_session(session, tg_user_id)
            _answer_callback(cb_id)
            _finish_cancellation(session, req_id, tg_user_id, "", chat_id)
            return

        _answer_callback(cb_id)
        return

    # Request action callbacks: dr:take:<id>, dr:done:<id>, dr:cancel:<id>
    parts = data.split(":")
    if len(parts) == 3 and parts[0] == "dr" and parts[2].isdigit():
        action, req_id = parts[1], int(parts[2])
        if action == "take":
            if not _is_operator(tg_user_id):
                _answer_callback(cb_id, "Принимать заявки может только оператор.", show_alert=True)
                return
            req = session.get(FarmRequest, req_id)
            if req is None:
                _answer_callback(cb_id, "Заявка не найдена.", show_alert=True)
                return
            if not _can_operate_request(req, tg_user_id):
                _answer_callback(cb_id, "Эта заявка назначена другому оператору.", show_alert=True)
                return
            try:
                req = take_request(session, req_id, operator_tg_id=tg_user_id, operator_name=user_name)
            except ValueError as exc:
                _answer_callback(cb_id, str(exc), show_alert=True)
                return
            _answer_callback(cb_id, "Принято в работу")
            extra_card = (chat_id, clicked_msg_id) if clicked_msg_id is not None else None
            _sync_cards(req, extra_operator_card=extra_card)
            if req.requester_tg_chat_id:
                _send_message(
                    req.requester_tg_chat_id,
                    f"⏳ Заявка <b>#{req.id}</b> принята в работу ({html.escape(req.operator_name)}).",
                )
            return

        if action == "done":
            if not _is_operator(tg_user_id):
                _answer_callback(cb_id, "Завершать заявки может только оператор.", show_alert=True)
                return
            req = session.get(FarmRequest, req_id)
            if req is None:
                _answer_callback(cb_id, "Заявка не найдена.", show_alert=True)
                return
            if not _can_operate_request(req, tg_user_id):
                _answer_callback(cb_id, "Эта заявка назначена другому оператору.", show_alert=True)
                return
            if req.status != "in_progress":
                _answer_callback(cb_id, f"Нельзя завершить (статус: {status_label(req.status)}).", show_alert=True)
                return
            _answer_callback(cb_id)
            first_complete_step = _first_complete_step(req.request_kind)
            _prompt_complete_step(
                session,
                chat_id,
                tg_user_id,
                req_id,
                first_complete_step,
                {},
                request_kind=req.request_kind or "",
                total_accounts=req.ad_accounts_count or 1,
            )
            return

        if action == "cancel":
            req = session.get(FarmRequest, req_id)
            if req is None:
                _answer_callback(cb_id, "Заявка не найдена.", show_alert=True)
                return
            is_op = _is_operator(tg_user_id)
            if req.status in _TERMINAL_STATUSES:
                _answer_callback(cb_id, "Заявка уже закрыта.", show_alert=True)
                return
            if is_op and not _can_operate_request(req, tg_user_id):
                _answer_callback(cb_id, "Эта заявка назначена другому оператору.", show_alert=True)
                return
            if not is_op and (tg_user_id != req.requester_tg_id or req.status != "new"):
                _answer_callback(cb_id, "Отменить эту заявку может только оператор.", show_alert=True)
                return
            _answer_callback(cb_id)
            msg_id = _send_message(
                chat_id,
                f"Укажите причину отмены заявки <b>#{req.id}</b> (необязательно):",
                reply_markup={"inline_keyboard": [
                    [{"text": "Пропустить и отменить", "callback_data": _CB_WIZ_SKIP_CANCEL_REASON}],
                    [{"text": "Назад", "callback_data": _CB_WIZ_CANCEL}],
                ]},
            )
            _set_session(
                session,
                tg_user_id=tg_user_id,
                chat_id=chat_id,
                flow="cancel",
                step="reason",
                target_request_id=req_id,
                draft={},
                prompt_message_id=msg_id,
            )
            return

    _answer_callback(cb_id)


def handle_update(update: dict[str, Any], db: Session | None = None) -> None:
    """Process one Telegram Update (`message` or `callback_query`)."""
    def apply(session: Session) -> None:
        if "callback_query" in update and isinstance(update["callback_query"], dict):
            _handle_callback(session, update["callback_query"])
        elif "message" in update and isinstance(update["message"], dict):
            _handle_text_message(session, update["message"])

    _with_db(db, apply)


# ── Overdue reminders ─────────────────────────────────────────────────────────

def _fmt_age(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    minutes = total // 60
    if minutes < 60:
        return f"{max(1, minutes)} мин"
    hours, rem_min = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} ч {rem_min} мин" if rem_min else f"{hours} ч"
    days, rem_hours = divmod(hours, 24)
    return f"{days} д {rem_hours} ч" if rem_hours else f"{days} д"


def _reminder_due(base_ts: float, last_at: float | None, *, now_ts: float, after_min: int, repeat_min: int) -> bool:
    if after_min <= 0:
        return False
    if now_ts - base_ts < after_min * 60:
        return False
    if last_at is None:
        return True
    if repeat_min <= 0:
        return False
    return (now_ts - last_at) >= repeat_min * 60


def send_overdue_reminders(db: Session | None = None, *, now: float | None = None) -> dict[str, int]:
    """Send Telegram reminders for untaken (`new`) and stuck (`in_progress`) requests."""
    counts = {"untaken": 0, "in_progress": 0}
    untaken_min = int(settings.FARM_REQUESTS_UNTAKEN_REMIND_MINUTES)
    in_prog_min = int(settings.FARM_REQUESTS_IN_PROGRESS_REMIND_MINUTES)
    repeat_min = int(settings.FARM_REQUESTS_REMIND_REPEAT_MINUTES)
    if untaken_min <= 0 and in_prog_min <= 0:
        return counts
    op_ids = _operator_ids()
    if not op_ids:
        return counts

    now_ts = time.time() if now is None else float(now)

    def apply(session: Session) -> dict[str, int]:
        rows = list(
            session.scalars(
                select(FarmRequest).where(
                    FarmRequest.queue_key == settings.FARM_REQUESTS_QUEUE_KEY,
                    FarmRequest.status.in_(_OPEN_STATUSES),
                )
            )
        )
        changed = False
        for req in rows:
            data = dict(req.creation_data_json or {})
            rem = dict(data.get("_reminders") or {})

            if req.status == "new":
                last_at = rem.get("untaken_last_at")
                if not _reminder_due(req.created_at, last_at, now_ts=now_ts, after_min=untaken_min, repeat_min=repeat_min):
                    continue
                age = _fmt_age(now_ts - req.created_at)
                prio = " · 🔥 <b>СРОЧНО</b>" if req.priority == "urgent" else ""
                text = (
                    f"⏰ <b>Напоминание: заявка #{req.id} не принята в работу</b>{prio}\n"
                    f"Ждёт уже: <b>{age}</b>\n\n"
                    f"{format_request_card(req, for_operator=True)}"
                )
                markup = _operator_markup(req)
                for chat_id in _delivery_targets(req):
                    _send_message(chat_id, text, reply_markup=markup)
                rem["untaken_last_at"] = now_ts
                data["_reminders"] = rem
                req.creation_data_json = data
                counts["untaken"] += 1
                changed = True
            elif req.status == "in_progress":
                base_ts = req.taken_at or req.created_at
                last_at = rem.get("in_progress_last_at")
                if not _reminder_due(base_ts, last_at, now_ts=now_ts, after_min=in_prog_min, repeat_min=repeat_min):
                    continue
                age = _fmt_age(now_ts - base_ts)
                prio = " · 🔥 <b>СРОЧНО</b>" if req.priority == "urgent" else ""
                text = (
                    f"⏰ <b>Напоминание: заявка #{req.id} в работе, но не завершена</b>{prio}\n"
                    f"В работе уже: <b>{age}</b>\n\n"
                    f"{format_request_card(req, for_operator=True)}"
                )
                targets = [req.operator_tg_id] if req.operator_tg_id else _delivery_targets(req)
                markup = _operator_markup(req)
                for chat_id in targets:
                    if chat_id:
                        _send_message(str(chat_id), text, reply_markup=markup)
                rem["in_progress_last_at"] = now_ts
                data["_reminders"] = rem
                req.creation_data_json = data
                counts["in_progress"] += 1
                changed = True

        if changed:
            session.commit()
        return counts

    return _with_db(db, apply)


# ── Long-polling lifecycle ────────────────────────────────────────────────────

def _consume(data: dict[str, Any] | None) -> None:
    global _offset
    if not data:
        return
    for update in data.get("result") or []:
        _offset = max(_offset, int(update["update_id"]) + 1)
        try:
            handle_update(update)
        except Exception:
            log.exception("farm_requests_tg update failed")


async def _poll() -> None:
    await asyncio.to_thread(_post, "deleteWebhook", {})
    while True:
        data = await asyncio.to_thread(
            _post,
            "getUpdates",
            {"offset": _offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]},
            35,
        )
        if data is None:
            await asyncio.sleep(3)
            continue
        await asyncio.to_thread(_consume, data)


async def _remind_loop() -> None:
    while True:
        interval = max(10, int(settings.FARM_REQUESTS_REMIND_CHECK_SECONDS))
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(send_overdue_reminders)
        except Exception:
            log.exception("farm_requests_tg reminder check failed")


async def _nocodb_loop() -> None:
    while True:
        interval = max(30, int(settings.NOCODB_SYNC_INTERVAL_SECONDS))
        await asyncio.sleep(interval)
        try:
            def _sync() -> None:
                with SessionLocal() as session:
                    if nocodb_sync.push_enabled():
                        nocodb_sync.push_pending_accounts(session)
                    if nocodb_sync.enabled():
                        nocodb_sync.pull_spend_and_status(session)
            await asyncio.to_thread(_sync)
        except Exception:
            log.exception("NocoDB background sync failed")


async def _ecards_loop() -> None:
    while True:
        interval = max(30, int(settings.ECARDS_SYNC_INTERVAL_SECONDS))
        await asyncio.sleep(interval)
        try:
            def _sync() -> None:
                with SessionLocal() as session:
                    if ecards_sync.enabled():
                        ecards_sync.pull_card_spend(session)
            await asyncio.to_thread(_sync)
        except Exception:
            log.exception("eCards background sync failed")


def start_polling() -> None:
    global _task, _remind_task, _nocodb_task, _ecards_task
    if not enabled() or _task is not None:
        return
    _task = asyncio.create_task(_poll())
    _remind_task = asyncio.create_task(_remind_loop())
    if nocodb_sync.enabled() and int(settings.NOCODB_SYNC_INTERVAL_SECONDS) > 0:
        _nocodb_task = asyncio.create_task(_nocodb_loop())
    if ecards_sync.enabled() and int(settings.ECARDS_SYNC_INTERVAL_SECONDS) > 0:
        _ecards_task = asyncio.create_task(_ecards_loop())
    log.info("farm_requests_tg polling started")


async def stop_polling() -> None:
    global _task, _remind_task, _nocodb_task, _ecards_task
    for task in (_task, _remind_task, _nocodb_task, _ecards_task):
        if task is None:
            continue
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    _task = None
    _remind_task = None
    _nocodb_task = None
    _ecards_task = None
