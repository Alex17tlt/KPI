"""Core domain logic for Financial Requests (SDK-agnostic, reusable after KPI merge)."""
from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from fin_requests.config import settings
from fin_requests.models import (
    ADMIN_ROLES,
    ALLOWED_TRANSITIONS,
    CREATABLE_ROLES,
    EDITABLE_STATUSES,
    HANDLER_ROLES,
    PRIVILEGED_ROLES,
    STATUS_CANCELED,
    STATUS_COMPLETED,
    STATUS_IN_PROGRESS,
    STATUS_LABELS,
    STATUS_POSTPONED,
    STATUS_QUEUED,
    TERMINAL_STATUSES,
    FinAuditLog,
    FinCurrency,
    FinDepartment,
    FinDraft,
    FinExpenseCategory,
    FinIdempotencyKey,
    FinOutbox,
    FinPaymentMethod,
    FinRequest,
    FinRequestCard,
    FinSequence,
    FinUrgency,
    FinUser,
    FinWorkerRouting,
)
from fin_requests.seed import is_finance_department_name, iter_configured_privileged_users
from fin_requests.validation import (
    ValidationError,
    parse_amount,
    parse_return_date,
    redact_sensitive,
    require_non_empty_text,
    today_local,
    utcnow,
    utcnow_iso,
    validate_currency_code,
    validate_decimals,
    validate_slack_id,
    validate_tg_id,
)

log = logging.getLogger("fin.service")


class FinError(Exception):
    """Base domain error with a user-facing Russian message."""


class UnauthorizedError(FinError):
    pass


class ForbiddenError(FinError):
    pass


class ConflictError(FinError):
    pass


class NotFoundError(FinError):
    pass


class DuplicateHashError(FinError):
    def __init__(self, duplicate_ids: list[str]):
        self.duplicate_ids = duplicate_ids
        joined = ", ".join(duplicate_ids)
        super().__init__(
            f"Этот HASH/подтверждение уже использовался в заявках: {joined}. "
            "Проверьте, что это не повторная оплата, и подтвердите закрытие вручную."
        )


# ---------------------------------------------------------------------------
# Auth & RBAC
# ---------------------------------------------------------------------------

def resolve_user(db: Session, platform: str, external_user_id: str) -> FinUser | None:
    ext = str(external_user_id or "").strip()
    if not ext:
        return None
    if platform == "telegram":
        return db.scalar(select(FinUser).where(FinUser.tg_user_id == ext))
    if platform == "slack":
        return db.scalar(select(FinUser).where(FinUser.slack_user_id == ext))
    return None


def require_active_user(db: Session, platform: str, external_user_id: str) -> FinUser:
    user = resolve_user(db, platform, external_user_id)
    if user is None or not user.is_active:
        raise UnauthorizedError(
            "У вас нет доступа к финансовому боту. Обратитесь к администратору, чтобы вас добавили в список."
        )
    return user


def _configured_privileged_ids(roles: frozenset[str] | set[str] | None = None) -> tuple[set[str], set[str]]:
    tg_ids: set[str] = set()
    slack_ids: set[str] = set()
    for entry in iter_configured_privileged_users():
        if roles is not None and entry["role"] not in roles:
            continue
        if entry["tg_id"]:
            tg_ids.add(entry["tg_id"])
        if entry["slack_id"]:
            slack_ids.add(entry["slack_id"])
    return tg_ids, slack_ids


def user_is_configured_privileged(user: FinUser, roles: frozenset[str] | set[str] | None = None) -> bool:
    tg_ids, slack_ids = _configured_privileged_ids(roles)
    tg_ok = bool(user.tg_user_id and user.tg_user_id in tg_ids)
    slack_ok = bool(user.slack_user_id and user.slack_user_id in slack_ids)
    return tg_ok or slack_ok


def is_locked_privileged_user(user: FinUser) -> bool:
    return user.role in PRIVILEGED_ROLES or user_is_configured_privileged(user, PRIVILEGED_ROLES)


def user_can_handle_fin(user: FinUser) -> bool:
    if not user.is_active:
        return False
    return user.role in HANDLER_ROLES and user_is_configured_privileged(user, HANDLER_ROLES)


def user_can_admin(user: FinUser) -> bool:
    if not user.is_active:
        return False
    return user.role in ADMIN_ROLES and user_is_configured_privileged(user, ADMIN_ROLES)


def require_fin_handler(db: Session, platform: str, external_user_id: str) -> FinUser:
    if platform != "telegram":
        # Server-side enforcement: Slack is strictly requester-only (TZ section 8).
        raise ForbiddenError("Финансовые операции доступны только в Telegram-боте.")
    user = require_active_user(db, platform, external_user_id)
    if not user_can_handle_fin(user):
        raise ForbiddenError("Эта операция доступна только сотрудникам финансового отдела.")
    return user


def require_admin(db: Session, platform: str, external_user_id: str) -> FinUser:
    if platform != "telegram":
        raise ForbiddenError("Админ-панель доступна только в Telegram-боте.")
    user = require_active_user(db, platform, external_user_id)
    if not user_can_admin(user):
        raise ForbiddenError("Доступ только для администратора или CFO.")
    return user


def get_active_fin_workers(db: Session) -> list[FinUser]:
    users = db.scalars(
        select(FinUser)
        .where(FinUser.is_active.is_(True), FinUser.role.in_(HANDLER_ROLES))
        .order_by(FinUser.full_name, FinUser.id)
    )
    return [user for user in users if user_can_handle_fin(user)]


def list_routable_handlers(db: Session) -> list[tuple[FinUser, bool]]:
    """Return all configured handlers (`admin`, `cfo`, `fin_worker`) paired with `receives_requests` flag."""
    role_order = {"admin": 0, "cfo": 1, "fin_worker": 2}
    users = sorted(
        get_active_fin_workers(db),
        key=lambda u: (role_order.get(u.role, 9), u.full_name, u.id),
    )
    routing_map = {
        row.user_id: bool(row.receives_requests)
        for row in db.scalars(select(FinWorkerRouting))
    }
    return [(user, routing_map.get(user.id, True)) for user in users]


def list_regular_fin_workers(db: Session) -> list[tuple[FinUser, bool]]:
    """Return all configured regular `fin_worker` users paired with `receives_requests` flag."""
    return [(user, enabled) for user, enabled in list_routable_handlers(db) if user.role == "fin_worker"]


def is_worker_receiving_requests(db: Session, user: FinUser) -> bool:
    """Return True if a handler (`fin_worker`, `cfo`, `admin`) is enabled to receive request notifications.

    All handlers follow their `FinWorkerRouting.receives_requests` flag (default True).
    """
    if not user_can_handle_fin(user):
        return False
    row = db.get(FinWorkerRouting, user.id)
    return True if row is None else bool(row.receives_requests)


def get_request_recipients(db: Session) -> list[FinUser]:
    """Return handlers who should receive new requests and can be assigned work."""
    routing_map = {
        row.user_id: bool(row.receives_requests)
        for row in db.scalars(select(FinWorkerRouting))
    }
    return [
        user
        for user in get_active_fin_workers(db)
        if routing_map.get(user.id, True)
    ]


def admin_set_worker_routing(
    db: Session,
    platform: str,
    ext_id: str,
    worker_user_id: int,
    *,
    receives_requests: bool,
) -> tuple[FinUser, bool]:
    """Enable or disable a handler (`fin_worker`, `cfo`, `admin`) in request notifications (Admin/CFO only)."""
    actor = require_admin(db, platform, ext_id)
    target = db.get(FinUser, int(worker_user_id))
    if target is None or not user_can_handle_fin(target):
        raise ValidationError(
            "Можно переключать уведомления о заявках только для финсотрудников, администраторов и CFO."
        )

    enabled = bool(receives_requests)
    row = db.get(FinWorkerRouting, target.id)
    if row is None:
        row = FinWorkerRouting(
            user_id=target.id,
            receives_requests=enabled,
            updated_by_id=actor.id,
            updated_at=utcnow_iso(),
        )
        db.add(row)
    else:
        row.receives_requests = enabled
        row.updated_by_id = actor.id
        row.updated_at = utcnow_iso()

    append_audit(
        db,
        actor=actor,
        actor_platform=platform,
        actor_external_id=str(ext_id),
        action="admin_set_worker_routing",
        details={
            "worker_user_id": target.id,
            "worker_name": target.full_name,
            "worker_role": target.role,
            "receives_requests": enabled,
        },
    )
    db.commit()
    return target, enabled


def admin_toggle_worker_routing(
    db: Session,
    platform: str,
    ext_id: str,
    worker_user_id: int,
) -> tuple[FinUser, bool]:
    """Flip a handler's (`fin_worker`, `cfo`, `admin`) `receives_requests` check mark (Admin/CFO only)."""
    require_admin(db, platform, ext_id)
    target = db.get(FinUser, int(worker_user_id))
    if target is None or not user_can_handle_fin(target):
        raise ValidationError(
            "Можно переключать уведомления о заявках только для финсотрудников, администраторов и CFO."
        )
    current = is_worker_receiving_requests(db, target)
    return admin_set_worker_routing(
        db, platform, ext_id, worker_user_id, receives_requests=not current
    )


def get_active_admins(db: Session) -> list[FinUser]:
    users = db.scalars(
        select(FinUser)
        .where(FinUser.is_active.is_(True), FinUser.role.in_(ADMIN_ROLES))
        .order_by(FinUser.id)
    )
    return [user for user in users if user_can_admin(user)]


# ---------------------------------------------------------------------------
# Audit & outbox helpers
# ---------------------------------------------------------------------------

def append_audit(
    db: Session,
    *,
    action: str,
    actor: FinUser | None = None,
    actor_platform: str = "system",
    actor_external_id: str = "",
    request_id: str | None = None,
    from_status: str | None = None,
    to_status: str | None = None,
    reason: str = "",
    details: dict[str, Any] | None = None,
) -> FinAuditLog:
    row = FinAuditLog(
        request_id=request_id,
        actor_user_id=actor.id if actor else None,
        actor_platform=actor_platform,
        actor_external_id=str(actor_external_id or ""),
        actor_name=actor.full_name if actor else "system",
        action=action,
        from_status=from_status,
        to_status=to_status,
        reason=(reason or "").strip(),
        details_json=details or {},
        created_at=utcnow_iso(),
    )
    db.add(row)
    return row


def enqueue_outbox(
    db: Session,
    kind: str,
    *,
    request_id: str | None = None,
    payload: dict[str, Any] | None = None,
    dedup_key: str | None = None,
) -> FinOutbox | None:
    if dedup_key:
        existing = db.scalar(select(FinOutbox).where(FinOutbox.dedup_key == dedup_key))
        if existing is not None:
            return existing
    now = utcnow_iso()
    item = FinOutbox(
        kind=kind,
        request_id=request_id,
        dedup_key=dedup_key,
        payload_json=payload or {},
        status="pending",
        attempts=0,
        next_run_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add(item)
    return item


def _enqueue_sheet_sync(db: Session, request_id: str, version: int) -> None:
    # Always syncs the CURRENT DB row (never a stale payload snapshot).
    enqueue_outbox(
        db,
        "sheet_sync",
        request_id=request_id,
        payload={"version": version},
        dedup_key=f"sheet_sync:{request_id}:v{version}",
    )


def _enqueue_card_refresh(db: Session, request_id: str, version: int) -> None:
    enqueue_outbox(
        db,
        "refresh_cards",
        request_id=request_id,
        payload={"version": version},
        dedup_key=f"refresh_cards:{request_id}:v{version}",
    )


def _next_request_id(db: Session) -> str:
    prefix = settings.request_id_prefix
    seq_name = f"request_{prefix}"
    row = db.get(FinSequence, seq_name)
    if row is None:
        row = FinSequence(name=seq_name, value=1)
        db.add(row)
        db.flush()
    else:
        db.execute(
            update(FinSequence)
            .where(FinSequence.name == seq_name)
            .values(value=FinSequence.value + 1)
        )
        db.flush()
        db.refresh(row)
    return f"{prefix}-{row.value:04d}"


# ---------------------------------------------------------------------------
# Dictionary reads
# ---------------------------------------------------------------------------

def list_departments(db: Session, *, active_only: bool = True) -> list[FinDepartment]:
    q = select(FinDepartment)
    if active_only:
        q = q.where(FinDepartment.is_active.is_(True))
    return list(db.scalars(q.order_by(FinDepartment.sort_order, FinDepartment.name)))


def list_departments_for_requester(db: Session, *, active_only: bool = True) -> list[FinDepartment]:
    """Return departments that a requester may belong to (excludes the Finance department)."""
    return [d for d in list_departments(db, active_only=active_only) if not is_finance_department_name(d.name)]


def list_categories(db: Session, *, active_only: bool = True) -> list[FinExpenseCategory]:
    q = select(FinExpenseCategory)
    if active_only:
        q = q.where(FinExpenseCategory.is_active.is_(True))
    return list(db.scalars(q.order_by(FinExpenseCategory.sort_order, FinExpenseCategory.name)))


def list_methods(db: Session, *, active_only: bool = True) -> list[FinPaymentMethod]:
    q = select(FinPaymentMethod)
    if active_only:
        q = q.where(FinPaymentMethod.is_active.is_(True))
    return list(db.scalars(q.order_by(FinPaymentMethod.sort_order, FinPaymentMethod.name)))


def list_currencies(db: Session, *, active_only: bool = True) -> list[FinCurrency]:
    q = select(FinCurrency)
    if active_only:
        q = q.where(FinCurrency.is_active.is_(True))
    return list(db.scalars(q.order_by(FinCurrency.sort_order, FinCurrency.code)))


def list_urgencies(db: Session, *, active_only: bool = True) -> list[FinUrgency]:
    q = select(FinUrgency)
    if active_only:
        q = q.where(FinUrgency.is_active.is_(True))
    return list(db.scalars(q.order_by(FinUrgency.priority.desc(), FinUrgency.name)))


def list_users(db: Session, *, active_only: bool = False) -> list[FinUser]:
    q = select(FinUser)
    if active_only:
        q = q.where(FinUser.is_active.is_(True))
    return list(db.scalars(q.order_by(FinUser.is_active.desc(), FinUser.role, FinUser.full_name, FinUser.id)))


# ---------------------------------------------------------------------------
# Requester self-department selection (first-time auth if not pre-assigned)
# ---------------------------------------------------------------------------

def set_own_department(
    db: Session, platform: str, external_user_id: str, department_id: int
) -> FinUser:
    user = require_active_user(db, platform, external_user_id)
    if user.department_id is not None:
        raise ValidationError(
            "Отдел уже закреплён за вашим профилем. Изменить его может только администратор или CFO."
        )
    dept = db.get(FinDepartment, department_id)
    if dept is None or not dept.is_active:
        raise ValidationError("Выбранный отдел недоступен.")
    if user.role == "requester" and is_finance_department_name(dept.name):
        raise ValidationError("Заявитель не может выбрать финансовый отдел.")
    user.department_id = dept.id
    append_audit(
        db,
        action="user_set_department",
        actor=user,
        actor_platform=platform,
        actor_external_id=external_user_id,
        details={"department_id": dept.id, "department_name": dept.name},
    )
    db.commit()
    db.refresh(user)
    return user


def set_own_buyer_tag(
    db: Session, platform: str, external_user_id: str, buyer_tag: str
) -> FinUser:
    user = require_active_user(db, platform, external_user_id)
    clean_tag = (buyer_tag or "").strip()[:100]
    if clean_tag == (user.buyer_tag or ""):
        return user
    old_tag = user.buyer_tag or ""
    user.buyer_tag = clean_tag
    append_audit(
        db,
        action="user_set_buyer_tag",
        actor=user,
        actor_platform=platform,
        actor_external_id=external_user_id,
        details={"old_buyer_tag": old_tag, "buyer_tag": clean_tag},
    )
    db.commit()
    db.refresh(user)
    return user


def auto_enroll_slack_requester(
    db: Session,
    slack_user_id: str,
    *,
    full_name: str,
    buyer_tag: str = "",
) -> FinUser:
    """Create a requester profile for a verified active workspace member on first Slack use.

    Existing users (including blocked users with `is_active=False`) are never
    overwritten or re-enabled.
    """
    sl = validate_slack_id(slack_user_id)
    if not sl:
        raise UnauthorizedError("Не удалось определить Slack user_id.")
    existing = resolve_user(db, "slack", sl)
    if existing is not None:
        if not existing.is_active:
            raise UnauthorizedError(
                "У вас нет доступа к финансовому боту. Обратитесь к администратору, чтобы вас добавили в список."
            )
        return existing
    _priv_tg, priv_sl = _configured_privileged_ids(PRIVILEGED_ROLES)
    if sl in priv_sl:
        raise UnauthorizedError(
            "Профиль привилегированного пользователя не найден в базе. Обратитесь к администратору."
        )
    clean_name = (full_name or "").strip()[:200] or sl
    clean_tag = (buyer_tag or "").strip()[:100]
    user = FinUser(
        full_name=clean_name,
        buyer_tag=clean_tag,
        tg_user_id=None,
        slack_user_id=sl,
        department_id=None,
        role="requester",
        is_active=True,
    )
    try:
        db.add(user)
        db.flush()
        append_audit(
            db,
            action="slack_auto_enroll",
            actor=user,
            actor_platform="slack",
            actor_external_id=sl,
            details={"user_id": user.id, "full_name": clean_name, "slack_user_id": sl},
        )
        db.commit()
        db.refresh(user)
        log.info("Auto-enrolled Slack requester id=%s slack_id=%s name=%r", user.id, sl, clean_name)
        return user
    except IntegrityError:
        db.rollback()
        existing = resolve_user(db, "slack", sl)
        if existing is not None and existing.is_active:
            return existing
        raise UnauthorizedError(
            "У вас нет доступа к финансовому боту. Обратитесь к администратору, чтобы вас добавили в список."
        )


# ---------------------------------------------------------------------------
# Draft management (wizards & previews; never exported to Google Sheets)
# ---------------------------------------------------------------------------

def get_draft(db: Session, platform: str, external_user_id: str) -> FinDraft | None:
    return db.scalar(
        select(FinDraft).where(
            FinDraft.platform == platform,
            FinDraft.external_user_id == str(external_user_id),
        )
    )


def save_draft(
    db: Session,
    platform: str,
    external_user_id: str,
    *,
    kind: str,
    step: str,
    payload: dict[str, Any] | None = None,
    chat_id: str = "",
    target_request_id: str | None = None,
    target_version: int | None = None,
) -> FinDraft:
    ext = str(external_user_id)
    draft = get_draft(db, platform, ext)
    if draft is None:
        draft = FinDraft(
            platform=platform,
            external_user_id=ext,
            chat_id=str(chat_id or ""),
            kind=kind,
            step=step,
            target_request_id=target_request_id,
            target_version=target_version,
            payload_json=dict(payload or {}),
            version=1,
        )
        db.add(draft)
    else:
        draft.kind = kind
        draft.step = step
        draft.chat_id = str(chat_id or draft.chat_id)
        draft.target_request_id = target_request_id
        draft.target_version = target_version
        draft.payload_json = dict(payload or {})
        draft.version += 1
        draft.updated_at = utcnow_iso()
    db.commit()
    db.refresh(draft)
    return draft


def clear_draft(db: Session, platform: str, external_user_id: str) -> None:
    draft = get_draft(db, platform, external_user_id)
    if draft is not None:
        db.delete(draft)
        db.commit()


# ---------------------------------------------------------------------------
# Request creation & idempotent confirmation
# ---------------------------------------------------------------------------

def _validate_request_fields(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate editable request fields against active dictionaries and decimal rules."""
    cat_id = payload.get("category_id")
    if not cat_id:
        raise ValidationError("Выберите категорию расхода.")
    category = db.get(FinExpenseCategory, int(cat_id))
    if category is None or not category.is_active:
        raise ValidationError("Выбранная категория расхода недоступна.")

    method_id = payload.get("method_id")
    if not method_id:
        raise ValidationError("Выберите метод оплаты.")
    method = db.get(FinPaymentMethod, int(method_id))
    if method is None or not method.is_active:
        raise ValidationError("Выбранный метод оплаты недоступен.")

    currency_code = (payload.get("currency_code") or "").strip().upper()
    currency = db.scalar(
        select(FinCurrency).where(FinCurrency.code == currency_code, FinCurrency.is_active.is_(True))
    )
    if currency is None:
        raise ValidationError("Выберите активную валюту из справочника.")

    amount_str, _amount_dec = parse_amount(
        payload.get("amount_raw") or payload.get("amount_str") or "", currency.decimals
    )

    urgency_id = payload.get("urgency_id")
    if not urgency_id:
        raise ValidationError("Выберите срочность заявки.")
    urgency = db.get(FinUrgency, int(urgency_id))
    if urgency is None or not urgency.is_active:
        raise ValidationError("Выбранная срочность недоступна.")

    requisites = require_non_empty_text(payload.get("requisites"), "Реквизиты", max_len=2000)
    requester_comment = require_non_empty_text(
        payload.get("requester_comment"), "Комментарий заявителя", max_len=2000
    )

    return {
        "category_id": category.id,
        "category_name": category.name,
        "method_id": method.id,
        "method_name": method.name,
        "requires_hash": bool(method.requires_hash),
        "amount_str": amount_str,
        "currency_code": currency.code,
        "currency_decimals": currency.decimals,
        "urgency_id": urgency.id,
        "urgency_name": urgency.name,
        "urgency_priority": urgency.priority,
        "is_urgent": bool(urgency.is_urgent),
        "requisites": requisites,
        "requester_comment": requester_comment,
    }


def validate_create_payload(
    db: Session,
    user: FinUser,
    payload: dict[str, Any],
    *,
    initial_department_id: int | None = None,
) -> dict[str, Any]:
    """Validate every required field against active dictionaries and decimal rules."""
    # Department is taken from the user's profile; initial_department_id is allowed only when unset.
    dept_id = user.department_id or initial_department_id
    if not dept_id:
        raise ValidationError("Отдел не указан. Выберите ваш отдел при первом входе или обратитесь к администратору.")
    dept = db.get(FinDepartment, int(dept_id))
    if dept is None or not dept.is_active:
        raise ValidationError("Выбранный отдел недоступен. Обратитесь к администратору.")
    if user.role == "requester" and is_finance_department_name(dept.name):
        raise ValidationError("Заявитель не может подать заявку от финансового отдела.")

    fields = _validate_request_fields(db, payload)
    buyer_tag = (
        str(payload.get("buyer_tag") or "").strip()[:100]
        if "buyer_tag" in payload
        else (user.buyer_tag or "")
    )
    return {
        "requester_name": user.full_name,
        "buyer_tag": buyer_tag,
        "department_id": dept.id,
        "department_name": dept.name,
        **fields,
    }


def validate_edit_payload(
    db: Session,
    req: FinRequest,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Validate editable fields for an existing request (department stays untouched)."""
    merged = {
        "category_id": payload.get("category_id", req.category_id),
        "method_id": payload.get("method_id", req.method_id),
        "currency_code": payload.get("currency_code", req.currency_code),
        "amount_raw": (
            payload["amount_raw"]
            if "amount_raw" in payload
            else payload.get("amount_str", req.amount_str)
        ),
        "urgency_id": payload.get("urgency_id", req.urgency_id),
        "requisites": payload.get("requisites", req.requisites),
        "requester_comment": payload.get("requester_comment", req.requester_comment),
    }
    fields = _validate_request_fields(db, merged)
    buyer_tag = (
        str(payload.get("buyer_tag") or "").strip()[:100]
        if "buyer_tag" in payload
        else (req.buyer_tag or "")
    )
    return {
        "buyer_tag": buyer_tag,
        **fields,
    }


def can_requester_edit_request(req: FinRequest, user: FinUser) -> bool:
    """Return True if the requester owns the request and its status allows editing."""
    return (
        req.requester_user_id == user.id
        and req.status in EDITABLE_STATUSES
        and not req.paid_at
    )


def confirm_request(
    db: Session,
    *,
    platform: str,
    external_user_id: str,
    chat_id: str,
    payload: dict[str, Any],
    idempotency_key: str,
    clear_user_draft: bool = True,
) -> tuple[FinRequest, bool]:
    """Create a confirmed QUEUED request atomically.

    Returns `(request, created_now)`. If `idempotency_key` was already processed,
    returns the existing request with `created_now=False` (no duplicate created!).
    """
    user = require_active_user(db, platform, external_user_id)

    idem = db.get(FinIdempotencyKey, idempotency_key)
    if idem is not None and idem.result_ref:
        existing = db.get(FinRequest, idem.result_ref)
        if existing is not None:
            return existing, False

    clean = validate_create_payload(db, user, payload)
    now = utcnow_iso()

    try:
        # Reserve idempotency key first inside the same transaction.
        db.add(FinIdempotencyKey(key=idempotency_key, kind="create_request", result_ref="", created_at=now))
        db.flush()

        req_id = _next_request_id(db)
        req = FinRequest(
            id=req_id,
            status=STATUS_QUEUED,
            version=1,
            source_platform=platform,
            source_user_id=str(external_user_id),
            source_chat_id=str(chat_id),
            requester_user_id=user.id,
            requester_name=clean["requester_name"],
            buyer_tag=clean["buyer_tag"],
            department_id=clean["department_id"],
            department_name=clean["department_name"],
            category_id=clean["category_id"],
            category_name=clean["category_name"],
            method_id=clean["method_id"],
            method_name=clean["method_name"],
            requires_hash=clean["requires_hash"],
            amount_str=clean["amount_str"],
            currency_code=clean["currency_code"],
            currency_decimals=clean["currency_decimals"],
            converted_usd=None,  # Intentionally blank until CFO approves FX policy
            requisites=clean["requisites"],
            requester_comment=clean["requester_comment"],
            urgency_id=clean["urgency_id"],
            urgency_name=clean["urgency_name"],
            urgency_priority=clean["urgency_priority"],
            is_urgent=clean["is_urgent"],
            created_at=now,
            updated_at=now,
        )
        db.add(req)

        idem_row = db.get(FinIdempotencyKey, idempotency_key)
        if idem_row is not None:
            idem_row.result_ref = req_id

        append_audit(
            db,
            request_id=req_id,
            actor=user,
            actor_platform=platform,
            actor_external_id=str(external_user_id),
            action="create_request",
            from_status=None,
            to_status=STATUS_QUEUED,
            details={
                "source_platform": platform,
                "department": clean["department_name"],
                "category": clean["category_name"],
                "method": clean["method_name"],
                "amount": clean["amount_str"],
                "currency": clean["currency_code"],
                "urgency": clean["urgency_name"],
                "requisites": redact_sensitive(clean["requisites"]),
            },
        )

        _enqueue_sheet_sync(db, req_id, 1)
        enqueue_outbox(
            db,
            "notify_fin_new",
            request_id=req_id,
            payload={"urgent": clean["is_urgent"]},
            dedup_key=f"notify_fin_new:{req_id}",
        )

        if clear_user_draft:
            draft = get_draft(db, platform, external_user_id)
            if draft is not None and draft.kind == "create":
                db.delete(draft)

        db.commit()
        db.refresh(req)
        log.info(
            "Created fin request id=%s platform=%s dept=%s amount=%s %s req=%s",
            req.id,
            platform,
            req.department_name,
            req.amount_str,
            req.currency_code,
            redact_sensitive(req.requisites),
        )
        return req, True
    except IntegrityError:
        db.rollback()
        idem = db.get(FinIdempotencyKey, idempotency_key)
        if idem is not None and idem.result_ref:
            existing = db.get(FinRequest, idem.result_ref)
            if existing is not None:
                return existing, False
        raise


# ---------------------------------------------------------------------------
# Card tracking
# ---------------------------------------------------------------------------

def register_card(
    db: Session,
    *,
    request_id: str,
    platform: str,
    chat_id: str,
    message_id: str,
    card_role: str,
    user_id: int | None = None,
) -> None:
    chat_s = str(chat_id)
    msg_s = str(message_id)
    existing = db.scalar(
        select(FinRequestCard).where(
            FinRequestCard.request_id == request_id,
            FinRequestCard.platform == platform,
            FinRequestCard.chat_id == chat_s,
            FinRequestCard.message_id == msg_s,
        )
    )
    if existing is None:
        db.add(
            FinRequestCard(
                request_id=request_id,
                platform=platform,
                chat_id=chat_s,
                message_id=msg_s,
                card_role=card_role,
                user_id=user_id,
            )
        )
        db.commit()


def get_cards_for_request(db: Session, request_id: str) -> list[FinRequestCard]:
    return list(
        db.scalars(
            select(FinRequestCard).where(FinRequestCard.request_id == request_id)
        )
    )


# ---------------------------------------------------------------------------
# State machine transitions (Telegram fin workers / CFO / Admin only)
# ---------------------------------------------------------------------------

def _assert_transition(current: str, target: str) -> None:
    if current in TERMINAL_STATUSES:
        raise ConflictError(
            f"Заявка находится в конечном статусе «{STATUS_LABELS.get(current, current)}» и не может быть изменена."
        )
    if target not in ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise ConflictError(
            f"Недопустимый переход статуса: «{STATUS_LABELS.get(current, current)}» → «{STATUS_LABELS.get(target, target)}»."
        )


def take_in_work(
    db: Session,
    *,
    platform: str,
    external_user_id: str,
    request_id: str,
    expected_version: int | None = None,
) -> FinRequest:
    """Atomically claim a QUEUED request. Prevents two fin workers from grabbing it."""
    actor = require_fin_handler(db, platform, external_user_id)
    if actor.role not in ADMIN_ROLES and not is_worker_receiving_requests(db, actor):
        raise ForbiddenError(
            "Вы сейчас отключены от получения и взятия новых заявок. Обратитесь к администратору или CFO."
        )
    req = db.get(FinRequest, request_id)
    if req is None:
        raise NotFoundError(f"Заявка {request_id} не найдена.")
    if req.status != STATUS_QUEUED:
        if req.assignee_name:
            raise ConflictError(
                f"Заявку {req.id} уже взял в работу {req.assignee_name} (статус: {STATUS_LABELS.get(req.status, req.status)})."
            )
        raise ConflictError(
            f"Нельзя взять заявку {req.id} в работу из статуса «{STATUS_LABELS.get(req.status, req.status)}»."
        )

    now = utcnow_iso()
    where_clauses = [
        FinRequest.id == request_id,
        FinRequest.status == STATUS_QUEUED,
    ]
    if expected_version is not None:
        where_clauses.append(FinRequest.version == expected_version)

    result = db.execute(
        update(FinRequest)
        .where(and_(*where_clauses))
        .values(
            status=STATUS_IN_PROGRESS,
            assignee_user_id=actor.id,
            assignee_name=actor.full_name,
            accepted_at=now,
            version=FinRequest.version + 1,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        db.rollback()
        fresh = db.get(FinRequest, request_id)
        if fresh and fresh.assignee_name:
            raise ConflictError(f"Заявку {request_id} уже взял в работу {fresh.assignee_name}.")
        raise ConflictError("Заявка уже изменилась. Обновите карточку.")

    db.expire_all()
    fresh = db.get(FinRequest, request_id)
    assert fresh is not None

    append_audit(
        db,
        request_id=fresh.id,
        actor=actor,
        actor_platform=platform,
        actor_external_id=str(external_user_id),
        action="take_in_work",
        from_status=STATUS_QUEUED,
        to_status=STATUS_IN_PROGRESS,
    )
    _enqueue_sheet_sync(db, fresh.id, fresh.version)
    _enqueue_card_refresh(db, fresh.id, fresh.version)
    enqueue_outbox(
        db,
        "notify_requester_status",
        request_id=fresh.id,
        payload={"status": STATUS_IN_PROGRESS, "assignee_name": actor.full_name},
        dedup_key=f"notify_req:{fresh.id}:v{fresh.version}",
    )
    db.commit()
    db.refresh(fresh)
    return fresh


def postpone_request(
    db: Session,
    *,
    platform: str,
    external_user_id: str,
    request_id: str,
    reason: str,
    return_date_raw: str,
    expected_version: int | None = None,
) -> FinRequest:
    actor = require_fin_handler(db, platform, external_user_id)
    clean_reason = require_non_empty_text(reason, "Причина отложения", max_len=1000)
    return_date = parse_return_date(return_date_raw)

    req = db.get(FinRequest, request_id)
    if req is None:
        raise NotFoundError(f"Заявка {request_id} не найдена.")
    _assert_transition(req.status, STATUS_POSTPONED)
    if req.paid_at:
        raise ConflictError("Нельзя отложить заявку с уже проведённым платежом.")

    old_status = req.status
    now = utcnow_iso()
    where_clauses = [FinRequest.id == request_id, FinRequest.status == old_status, FinRequest.paid_at.is_(None)]
    if expected_version is not None:
        where_clauses.append(FinRequest.version == expected_version)

    result = db.execute(
        update(FinRequest)
        .where(and_(*where_clauses))
        .values(
            status=STATUS_POSTPONED,
            assignee_user_id=req.assignee_user_id or actor.id,
            assignee_name=req.assignee_name or actor.full_name,
            postpone_reason=clean_reason,
            postpone_until=return_date,
            postpone_reminded_for=None,
            version=FinRequest.version + 1,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        db.rollback()
        raise ConflictError("Заявка уже изменилась. Обновите карточку.")

    db.expire_all()
    fresh = db.get(FinRequest, request_id)
    assert fresh is not None

    append_audit(
        db,
        request_id=fresh.id,
        actor=actor,
        actor_platform=platform,
        actor_external_id=str(external_user_id),
        action="postpone",
        from_status=old_status,
        to_status=STATUS_POSTPONED,
        reason=clean_reason,
        details={"postpone_until": return_date},
    )
    _enqueue_sheet_sync(db, fresh.id, fresh.version)
    _enqueue_card_refresh(db, fresh.id, fresh.version)
    enqueue_outbox(
        db,
        "notify_requester_status",
        request_id=fresh.id,
        payload={"status": STATUS_POSTPONED, "reason": clean_reason, "postpone_until": return_date},
        dedup_key=f"notify_req:{fresh.id}:v{fresh.version}",
    )
    db.commit()
    db.refresh(fresh)
    return fresh


def return_to_queue(
    db: Session,
    *,
    platform: str,
    external_user_id: str,
    request_id: str,
    reason: str,
    expected_version: int | None = None,
) -> FinRequest:
    actor = require_fin_handler(db, platform, external_user_id)
    clean_reason = require_non_empty_text(reason, "Причина возврата в очередь", max_len=1000)

    req = db.get(FinRequest, request_id)
    if req is None:
        raise NotFoundError(f"Заявка {request_id} не найдена.")
    _assert_transition(req.status, STATUS_QUEUED)
    if req.paid_at:
        raise ConflictError("Нельзя вернуть в очередь заявку с уже проведённым платежом.")

    old_status = req.status
    now = utcnow_iso()
    where_clauses = [FinRequest.id == request_id, FinRequest.status == old_status, FinRequest.paid_at.is_(None)]
    if expected_version is not None:
        where_clauses.append(FinRequest.version == expected_version)

    result = db.execute(
        update(FinRequest)
        .where(and_(*where_clauses))
        .values(
            status=STATUS_QUEUED,
            assignee_user_id=None,
            assignee_name="",
            accepted_at=None,
            postpone_reason="",
            postpone_until=None,
            postpone_reminded_for=None,
            version=FinRequest.version + 1,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        db.rollback()
        raise ConflictError("Заявка уже изменилась. Обновите карточку.")

    db.expire_all()
    fresh = db.get(FinRequest, request_id)
    assert fresh is not None

    append_audit(
        db,
        request_id=fresh.id,
        actor=actor,
        actor_platform=platform,
        actor_external_id=str(external_user_id),
        action="return_to_queue",
        from_status=old_status,
        to_status=STATUS_QUEUED,
        reason=clean_reason,
    )
    _enqueue_sheet_sync(db, fresh.id, fresh.version)
    _enqueue_card_refresh(db, fresh.id, fresh.version)
    enqueue_outbox(
        db,
        "notify_requester_status",
        request_id=fresh.id,
        payload={"status": STATUS_QUEUED, "reason": clean_reason},
        dedup_key=f"notify_req:{fresh.id}:v{fresh.version}",
    )
    db.commit()
    db.refresh(fresh)
    return fresh


def resume_request(
    db: Session,
    *,
    platform: str,
    external_user_id: str,
    request_id: str,
    expected_version: int | None = None,
) -> FinRequest:
    actor = require_fin_handler(db, platform, external_user_id)
    req = db.get(FinRequest, request_id)
    if req is None:
        raise NotFoundError(f"Заявка {request_id} не найдена.")
    if req.status != STATUS_POSTPONED:
        raise ConflictError(
            f"Возобновить можно только отложенную заявку (сейчас: {STATUS_LABELS.get(req.status, req.status)})."
        )

    now = utcnow_iso()
    where_clauses = [FinRequest.id == request_id, FinRequest.status == STATUS_POSTPONED]
    if expected_version is not None:
        where_clauses.append(FinRequest.version == expected_version)

    result = db.execute(
        update(FinRequest)
        .where(and_(*where_clauses))
        .values(
            status=STATUS_IN_PROGRESS,
            assignee_user_id=actor.id,
            assignee_name=actor.full_name,
            accepted_at=req.accepted_at or now,
            postpone_reason="",
            postpone_until=None,
            postpone_reminded_for=None,
            version=FinRequest.version + 1,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        db.rollback()
        raise ConflictError("Заявка уже изменилась. Обновите карточку.")

    db.expire_all()
    fresh = db.get(FinRequest, request_id)
    assert fresh is not None

    append_audit(
        db,
        request_id=fresh.id,
        actor=actor,
        actor_platform=platform,
        actor_external_id=str(external_user_id),
        action="resume",
        from_status=STATUS_POSTPONED,
        to_status=STATUS_IN_PROGRESS,
    )
    _enqueue_sheet_sync(db, fresh.id, fresh.version)
    _enqueue_card_refresh(db, fresh.id, fresh.version)
    enqueue_outbox(
        db,
        "notify_requester_status",
        request_id=fresh.id,
        payload={"status": STATUS_IN_PROGRESS, "assignee_name": actor.full_name},
        dedup_key=f"notify_req:{fresh.id}:v{fresh.version}",
    )
    db.commit()
    db.refresh(fresh)
    return fresh


def reassign_request(
    db: Session,
    *,
    platform: str,
    external_user_id: str,
    request_id: str,
    new_assignee_user_id: int,
    reason: str,
    expected_version: int | None = None,
) -> FinRequest:
    actor = require_fin_handler(db, platform, external_user_id)
    clean_reason = require_non_empty_text(reason, "Причина смены ответственного", max_len=1000)

    req = db.get(FinRequest, request_id)
    if req is None:
        raise NotFoundError(f"Заявка {request_id} не найдена.")
    if req.status in TERMINAL_STATUSES:
        raise ConflictError("Нельзя сменить ответственного у закрытой/отменённой заявки.")

    new_assignee = db.get(FinUser, int(new_assignee_user_id))
    if new_assignee is None or not user_can_handle_fin(new_assignee):
        raise ValidationError("Новый ответственный должен быть активным финсотрудником.")
    if not is_worker_receiving_requests(db, new_assignee):
        raise ValidationError(
            f"{new_assignee.full_name} сейчас отключён(а) от получения заявок. Включите галочку в админ-панели."
        )

    old_assignee = req.assignee_name
    now = utcnow_iso()
    where_clauses = [FinRequest.id == request_id, FinRequest.status == req.status]
    if expected_version is not None:
        where_clauses.append(FinRequest.version == expected_version)

    result = db.execute(
        update(FinRequest)
        .where(and_(*where_clauses))
        .values(
            assignee_user_id=new_assignee.id,
            assignee_name=new_assignee.full_name,
            version=FinRequest.version + 1,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        db.rollback()
        raise ConflictError("Заявка уже изменилась. Обновите карточку.")

    db.expire_all()
    fresh = db.get(FinRequest, request_id)
    assert fresh is not None

    append_audit(
        db,
        request_id=fresh.id,
        actor=actor,
        actor_platform=platform,
        actor_external_id=str(external_user_id),
        action="reassign",
        from_status=fresh.status,
        to_status=fresh.status,
        reason=clean_reason,
        details={
            "old_assignee": old_assignee,
            "new_assignee_id": new_assignee.id,
            "new_assignee": new_assignee.full_name,
        },
    )
    _enqueue_sheet_sync(db, fresh.id, fresh.version)
    _enqueue_card_refresh(db, fresh.id, fresh.version)
    db.commit()
    db.refresh(fresh)
    return fresh


def edit_request(
    db: Session,
    *,
    platform: str,
    external_user_id: str,
    request_id: str,
    payload: dict[str, Any],
    expected_version: int | None = None,
) -> tuple[FinRequest, dict[str, dict[str, str]]]:
    """Allow the requester to edit a QUEUED or POSTPONED request.

    Department is never modified. Updates version, logs redacted field diff in
    `fin_audit_log`, refreshes bot cards, syncs Google Sheets, and notifies fin
    handlers.

    Returns `(request, changes)` where `changes` is empty if nothing changed.
    """
    user = require_active_user(db, platform, external_user_id)
    req = db.get(FinRequest, request_id)
    if req is None:
        raise NotFoundError(f"Заявка {request_id} не найдена.")
    if req.requester_user_id != user.id:
        raise ForbiddenError("Редактировать заявку может только её автор.")
    if req.status not in EDITABLE_STATUSES or req.paid_at:
        raise ConflictError(
            f"Редактировать можно только заявки в статусах «В очереди» или «Отложенные» "
            f"(сейчас: «{STATUS_LABELS.get(req.status, req.status)}»)."
        )
    if expected_version is not None and req.version != expected_version:
        raise ConflictError("Заявка уже изменилась. Откройте её заново и попробуйте снова.")

    clean = validate_edit_payload(db, req, payload)

    changes: dict[str, dict[str, str]] = {}
    if (req.buyer_tag or "") != clean["buyer_tag"]:
        changes["buyer_tag"] = {"old": req.buyer_tag or "", "new": clean["buyer_tag"]}
    if req.category_id != clean["category_id"] or req.category_name != clean["category_name"]:
        changes["category_name"] = {"old": req.category_name, "new": clean["category_name"]}
    if (
        req.method_id != clean["method_id"]
        or req.method_name != clean["method_name"]
        or bool(req.requires_hash) != clean["requires_hash"]
    ):
        changes["method_name"] = {"old": req.method_name, "new": clean["method_name"]}
    if req.amount_str != clean["amount_str"] or req.currency_code != clean["currency_code"]:
        changes["amount"] = {
            "old": f"{req.amount_str} {req.currency_code}",
            "new": f"{clean['amount_str']} {clean['currency_code']}",
        }
    if (
        req.urgency_id != clean["urgency_id"]
        or req.urgency_name != clean["urgency_name"]
        or req.urgency_priority != clean["urgency_priority"]
        or bool(req.is_urgent) != clean["is_urgent"]
    ):
        changes["urgency_name"] = {"old": req.urgency_name, "new": clean["urgency_name"]}
    if req.requisites != clean["requisites"]:
        changes["requisites"] = {
            "old": req.requisites,
            "new": clean["requisites"],
        }
    if req.requester_comment != clean["requester_comment"]:
        changes["requester_comment"] = {
            "old": req.requester_comment,
            "new": clean["requester_comment"],
        }

    if not changes:
        return req, {}

    audit_changes = {
        key: (
            {
                "old": redact_sensitive(val["old"]),
                "new": redact_sensitive(val["new"]),
            }
            if key == "requisites"
            else val
        )
        for key, val in changes.items()
    }

    old_status = req.status
    now = utcnow_iso()
    where_clauses = [
        FinRequest.id == request_id,
        FinRequest.requester_user_id == user.id,
        FinRequest.status.in_(EDITABLE_STATUSES),
        FinRequest.paid_at.is_(None),
    ]
    if expected_version is not None:
        where_clauses.append(FinRequest.version == expected_version)

    result = db.execute(
        update(FinRequest)
        .where(and_(*where_clauses))
        .values(
            buyer_tag=clean["buyer_tag"],
            category_id=clean["category_id"],
            category_name=clean["category_name"],
            method_id=clean["method_id"],
            method_name=clean["method_name"],
            requires_hash=clean["requires_hash"],
            amount_str=clean["amount_str"],
            currency_code=clean["currency_code"],
            currency_decimals=clean["currency_decimals"],
            urgency_id=clean["urgency_id"],
            urgency_name=clean["urgency_name"],
            urgency_priority=clean["urgency_priority"],
            is_urgent=clean["is_urgent"],
            requisites=clean["requisites"],
            requester_comment=clean["requester_comment"],
            version=FinRequest.version + 1,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        db.rollback()
        raise ConflictError("Заявка уже изменилась и не может быть отредактирована. Откройте её заново.")

    db.expire_all()
    fresh = db.get(FinRequest, request_id)
    assert fresh is not None

    append_audit(
        db,
        request_id=fresh.id,
        actor=user,
        actor_platform=platform,
        actor_external_id=str(external_user_id),
        action="edit_request",
        from_status=old_status,
        to_status=old_status,
        details={
            "source_platform": platform,
            "changes": audit_changes,
        },
    )
    _enqueue_sheet_sync(db, fresh.id, fresh.version)
    _enqueue_card_refresh(db, fresh.id, fresh.version)
    enqueue_outbox(
        db,
        "notify_fin_edited",
        request_id=fresh.id,
        payload={
            "editor_name": user.full_name,
            "changes": changes,
            "urgent": fresh.is_urgent,
        },
        dedup_key=f"notify_fin_edited:{fresh.id}:v{fresh.version}",
    )
    db.commit()
    db.refresh(fresh)
    log.info(
        "Edited fin request id=%s platform=%s fields=%s",
        fresh.id,
        platform,
        sorted(changes.keys()),
    )
    return fresh, changes


def cancel_request(
    db: Session,
    *,
    platform: str,
    external_user_id: str,
    request_id: str,
    reason: str,
    expected_version: int | None = None,
) -> FinRequest:
    actor = require_fin_handler(db, platform, external_user_id)
    clean_reason = require_non_empty_text(reason, "Причина отмены", max_len=1000)

    req = db.get(FinRequest, request_id)
    if req is None:
        raise NotFoundError(f"Заявка {request_id} не найдена.")
    _assert_transition(req.status, STATUS_CANCELED)
    if req.paid_at:
        raise ConflictError("Нельзя отменить заявку после проведённого платежа.")

    old_status = req.status
    now = utcnow_iso()
    where_clauses = [FinRequest.id == request_id, FinRequest.status == old_status, FinRequest.paid_at.is_(None)]
    if expected_version is not None:
        where_clauses.append(FinRequest.version == expected_version)

    result = db.execute(
        update(FinRequest)
        .where(and_(*where_clauses))
        .values(
            status=STATUS_CANCELED,
            cancel_reason=clean_reason,
            canceled_at=now,
            version=FinRequest.version + 1,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        db.rollback()
        raise ConflictError("Заявка уже изменилась. Обновите карточку.")

    db.expire_all()
    fresh = db.get(FinRequest, request_id)
    assert fresh is not None

    append_audit(
        db,
        request_id=fresh.id,
        actor=actor,
        actor_platform=platform,
        actor_external_id=str(external_user_id),
        action="cancel",
        from_status=old_status,
        to_status=STATUS_CANCELED,
        reason=clean_reason,
    )
    _enqueue_sheet_sync(db, fresh.id, fresh.version)
    _enqueue_card_refresh(db, fresh.id, fresh.version)
    enqueue_outbox(
        db,
        "notify_requester_canceled",
        request_id=fresh.id,
        payload={"reason": clean_reason},
        dedup_key=f"notify_req:{fresh.id}:v{fresh.version}",
    )
    db.commit()
    db.refresh(fresh)
    return fresh


def find_duplicate_hashes(db: Session, payment_hash: str, *, exclude_request_id: str | None = None) -> list[str]:
    clean = (payment_hash or "").strip()
    if not clean:
        return []
    q = select(FinRequest.id).where(FinRequest.payment_hash == clean)
    if exclude_request_id:
        q = q.where(FinRequest.id != exclude_request_id)
    return list(db.scalars(q))


def validate_completion_payload(db: Session, req: FinRequest, payload: dict[str, Any]) -> dict[str, Any]:
    actual_currency_code = (payload.get("actual_currency_code") or req.currency_code).strip().upper()
    currency = db.scalar(
        select(FinCurrency).where(FinCurrency.code == actual_currency_code, FinCurrency.is_active.is_(True))
    )
    if currency is None:
        raise ValidationError("Выберите активную фактическую валюту из справочника.")

    fact_amount_str, fact_dec = parse_amount(
        payload.get("fact_amount_raw") or payload.get("fact_amount_str") or "",
        currency.decimals,
    )

    req_dec = Decimal(req.amount_str)
    differs = (actual_currency_code != req.currency_code) or (fact_dec != req_dec)
    diff_reason = (payload.get("amount_diff_reason") or "").strip()
    if differs and not diff_reason:
        raise ValidationError(
            "Фактическая сумма или валюта отличается от запрошенной — укажите причину расхождения."
        )

    payment_hash = (payload.get("payment_hash") or "").strip()
    attachment_ref = (payload.get("payment_attachment_ref") or "").strip()
    if req.requires_hash and not payment_hash:
        raise ValidationError(
            "Для этого метода оплаты требуется HASH / идентификатор транзакции."
        )
    if not req.requires_hash and not payment_hash and not attachment_ref:
        raise ValidationError(
            "Укажите подтверждение оплаты (номер транзакции/платёжки/ссылку) или приложите файл."
        )

    completion_comment = require_non_empty_text(
        payload.get("completion_comment"), "Комментарий выполненной задачи", max_len=2000
    )

    duplicate_ids = find_duplicate_hashes(db, payment_hash, exclude_request_id=req.id)

    return {
        "fact_amount_str": fact_amount_str,
        "actual_currency_code": actual_currency_code,
        "amount_diff_reason": diff_reason,
        "payment_hash": payment_hash,
        "payment_attachment_ref": attachment_ref,
        "completion_comment": completion_comment,
        "duplicate_hash_ids": duplicate_ids,
        "differs": differs,
    }


def complete_request(
    db: Session,
    *,
    platform: str,
    external_user_id: str,
    request_id: str,
    payload: dict[str, Any],
    confirm_duplicate_hash: bool = False,
    expected_version: int | None = None,
) -> FinRequest:
    actor = require_fin_handler(db, platform, external_user_id)
    req = db.get(FinRequest, request_id)
    if req is None:
        raise NotFoundError(f"Заявка {request_id} не найдена.")
    _assert_transition(req.status, STATUS_COMPLETED)

    clean = validate_completion_payload(db, req, payload)
    if clean["duplicate_hash_ids"] and not confirm_duplicate_hash:
        raise DuplicateHashError(clean["duplicate_hash_ids"])

    now = utcnow_iso()
    where_clauses = [FinRequest.id == request_id, FinRequest.status == STATUS_IN_PROGRESS]
    if expected_version is not None:
        where_clauses.append(FinRequest.version == expected_version)

    result = db.execute(
        update(FinRequest)
        .where(and_(*where_clauses))
        .values(
            status=STATUS_COMPLETED,
            assignee_user_id=req.assignee_user_id or actor.id,
            assignee_name=req.assignee_name or actor.full_name,
            fact_amount_str=clean["fact_amount_str"],
            actual_currency_code=clean["actual_currency_code"],
            amount_diff_reason=clean["amount_diff_reason"],
            payment_hash=clean["payment_hash"],
            payment_attachment_ref=clean["payment_attachment_ref"],
            completion_comment=clean["completion_comment"],
            paid_at=now,
            completed_at=now,
            version=FinRequest.version + 1,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        db.rollback()
        raise ConflictError("Заявка уже закрыта или изменилась. Повторное закрытие невозможно.")

    db.expire_all()
    fresh = db.get(FinRequest, request_id)
    assert fresh is not None

    append_audit(
        db,
        request_id=fresh.id,
        actor=actor,
        actor_platform=platform,
        actor_external_id=str(external_user_id),
        action="complete",
        from_status=STATUS_IN_PROGRESS,
        to_status=STATUS_COMPLETED,
        reason=clean["amount_diff_reason"],
        details={
            "fact_amount": clean["fact_amount_str"],
            "actual_currency": clean["actual_currency_code"],
            "has_hash": bool(clean["payment_hash"]),
            "hash_redacted": redact_sensitive(clean["payment_hash"], keep_len=4),
            "duplicate_hash_confirmed": bool(clean["duplicate_hash_ids"]),
        },
    )
    _enqueue_sheet_sync(db, fresh.id, fresh.version)
    _enqueue_card_refresh(db, fresh.id, fresh.version)
    enqueue_outbox(
        db,
        "notify_requester_completed",
        request_id=fresh.id,
        payload={"completed_at": now},
        dedup_key=f"notify_completed:{fresh.id}",
    )
    db.commit()
    db.refresh(fresh)
    return fresh


# ---------------------------------------------------------------------------
# Queue queries, search, and reminders
# ---------------------------------------------------------------------------

def get_request(db: Session, request_id: str) -> FinRequest | None:
    return db.get(FinRequest, (request_id or "").strip().upper())


def list_requests_for_requester(
    db: Session,
    platform: str,
    external_user_id: str,
    *,
    limit: int = 15,
    statuses: frozenset[str] | set[str] | None = None,
) -> list[FinRequest]:
    user = require_active_user(db, platform, external_user_id)
    q = select(FinRequest).where(FinRequest.requester_user_id == user.id)
    if statuses is not None:
        q = q.where(FinRequest.status.in_(statuses))
    return list(db.scalars(q.order_by(FinRequest.created_at.desc()).limit(limit)))


def list_queue(
    db: Session,
    *,
    status: str | None = None,
    assignee_user_id: int | None = None,
    department_id: int | None = None,
    category_id: int | None = None,
    urgency_id: int | None = None,
    date_prefix: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> list[FinRequest]:
    q = select(FinRequest)
    if status:
        q = q.where(FinRequest.status == status)
    if assignee_user_id is not None:
        q = q.where(FinRequest.assignee_user_id == assignee_user_id)
    if department_id is not None:
        q = q.where(FinRequest.department_id == department_id)
    if category_id is not None:
        q = q.where(FinRequest.category_id == category_id)
    if urgency_id is not None:
        q = q.where(FinRequest.urgency_id == urgency_id)
    if date_prefix:
        q = q.where(FinRequest.created_at.like(f"{date_prefix.strip()}%"))
    q = q.order_by(FinRequest.urgency_priority.desc(), FinRequest.created_at.asc())
    return list(db.scalars(q.offset(offset).limit(limit)))


def get_audit_history(db: Session, request_id: str) -> list[FinAuditLog]:
    return list(
        db.scalars(
            select(FinAuditLog)
            .where(FinAuditLog.request_id == request_id)
            .order_by(FinAuditLog.id.asc())
        )
    )


def enqueue_due_postpone_reminders(db: Session) -> int:
    """Remind responsible fin worker when a POSTPONED request hits its return date.

    Does NOT automatically move the request back to QUEUED (per TZ section 4.3).
    """
    today = today_local().isoformat()
    due = list(
        db.scalars(
            select(FinRequest).where(
                FinRequest.status == STATUS_POSTPONED,
                FinRequest.postpone_until.is_not(None),
                FinRequest.postpone_until <= today,
                or_(
                    FinRequest.postpone_reminded_for.is_(None),
                    FinRequest.postpone_reminded_for < today,
                ),
            )
        )
    )
    count = 0
    for req in due:
        req.postpone_reminded_for = today
        enqueue_outbox(
            db,
            "notify_fin_postpone_due",
            request_id=req.id,
            payload={"postpone_until": req.postpone_until, "assignee_user_id": req.assignee_user_id},
            dedup_key=f"postpone_due:{req.id}:{today}",
        )
        count += 1
    if count:
        db.commit()
    return count


# ---------------------------------------------------------------------------
# Admin / CFO CRUD (all logged in fin_audit_log; soft-delete preserves history)
# ---------------------------------------------------------------------------

def _assert_unique_name(db: Session, model, name: str, *, exclude_id: int | None = None) -> str:
    clean = require_non_empty_text(name, "Название", max_len=200)
    q = select(model).where(model.name == clean)
    if exclude_id is not None:
        q = q.where(model.id != exclude_id)
    if db.scalar(q) is not None:
        raise ValidationError(f"Запись с названием «{clean}» уже существует.")
    return clean


def admin_create_department(db: Session, platform: str, ext_id: str, name: str) -> FinDepartment:
    actor = require_admin(db, platform, ext_id)
    clean = _assert_unique_name(db, FinDepartment, name)
    item = FinDepartment(name=clean, is_active=True)
    db.add(item)
    db.flush()
    append_audit(db, actor=actor, actor_platform=platform, actor_external_id=ext_id,
                 action="admin_create_department", details={"id": item.id, "name": clean})
    db.commit()
    db.refresh(item)
    return item


def admin_update_department(
    db: Session, platform: str, ext_id: str, item_id: int, *, name: str | None = None, is_active: bool | None = None
) -> FinDepartment:
    actor = require_admin(db, platform, ext_id)
    item = db.get(FinDepartment, item_id)
    if item is None:
        raise NotFoundError("Отдел не найден.")
    if name is not None:
        item.name = _assert_unique_name(db, FinDepartment, name, exclude_id=item_id)
    if is_active is not None:
        item.is_active = bool(is_active)
    append_audit(db, actor=actor, actor_platform=platform, actor_external_id=ext_id,
                 action="admin_update_department", details={"id": item.id, "name": item.name, "is_active": item.is_active})
    db.commit()
    db.refresh(item)
    return item


def admin_delete_department(
    db: Session,
    platform: str,
    ext_id: str,
    item_id: int,
) -> dict[str, Any]:
    """Permanently delete a department (Admin/CFO only).

    Users assigned to the department are unassigned. Historical requests keep
    the snapshot `department_name`; their `department_id` is cleared.
    """
    actor = require_admin(db, platform, ext_id)
    item = db.get(FinDepartment, int(item_id))
    if item is None:
        raise NotFoundError("Отдел не найден.")

    user_count = db.scalar(
        select(func.count()).select_from(FinUser).where(FinUser.department_id == item.id)
    ) or 0
    request_count = db.scalar(
        select(func.count()).select_from(FinRequest).where(FinRequest.department_id == item.id)
    ) or 0

    deleted_info = {
        "id": item.id,
        "name": item.name,
        "unassigned_users": int(user_count),
        "cleared_requests": int(request_count),
    }

    db.execute(update(FinUser).where(FinUser.department_id == item.id).values(department_id=None))
    db.execute(update(FinRequest).where(FinRequest.department_id == item.id).values(department_id=None))
    db.delete(item)
    append_audit(
        db,
        actor=actor,
        actor_platform=platform,
        actor_external_id=str(ext_id),
        action="admin_delete_department",
        details=deleted_info,
    )
    db.commit()
    return deleted_info


def admin_create_category(db: Session, platform: str, ext_id: str, name: str) -> FinExpenseCategory:
    actor = require_admin(db, platform, ext_id)
    clean = _assert_unique_name(db, FinExpenseCategory, name)
    item = FinExpenseCategory(name=clean, is_active=True)
    db.add(item)
    db.flush()
    append_audit(db, actor=actor, actor_platform=platform, actor_external_id=ext_id,
                 action="admin_create_category", details={"id": item.id, "name": clean})
    db.commit()
    db.refresh(item)
    return item


def admin_update_category(
    db: Session, platform: str, ext_id: str, item_id: int, *, name: str | None = None, is_active: bool | None = None
) -> FinExpenseCategory:
    actor = require_admin(db, platform, ext_id)
    item = db.get(FinExpenseCategory, item_id)
    if item is None:
        raise NotFoundError("Категория не найдена.")
    if name is not None:
        item.name = _assert_unique_name(db, FinExpenseCategory, name, exclude_id=item_id)
    if is_active is not None:
        item.is_active = bool(is_active)
    append_audit(db, actor=actor, actor_platform=platform, actor_external_id=ext_id,
                 action="admin_update_category", details={"id": item.id, "name": item.name, "is_active": item.is_active})
    db.commit()
    db.refresh(item)
    return item


def admin_create_method(
    db: Session, platform: str, ext_id: str, name: str, *, requires_hash: bool = True
) -> FinPaymentMethod:
    actor = require_admin(db, platform, ext_id)
    clean = _assert_unique_name(db, FinPaymentMethod, name)
    item = FinPaymentMethod(name=clean, requires_hash=bool(requires_hash), is_active=True)
    db.add(item)
    db.flush()
    append_audit(db, actor=actor, actor_platform=platform, actor_external_id=ext_id,
                 action="admin_create_method", details={"id": item.id, "name": clean, "requires_hash": item.requires_hash})
    db.commit()
    db.refresh(item)
    return item


def admin_update_method(
    db: Session,
    platform: str,
    ext_id: str,
    item_id: int,
    *,
    name: str | None = None,
    requires_hash: bool | None = None,
    is_active: bool | None = None,
) -> FinPaymentMethod:
    actor = require_admin(db, platform, ext_id)
    item = db.get(FinPaymentMethod, item_id)
    if item is None:
        raise NotFoundError("Метод оплаты не найден.")
    if name is not None:
        item.name = _assert_unique_name(db, FinPaymentMethod, name, exclude_id=item_id)
    if requires_hash is not None:
        item.requires_hash = bool(requires_hash)
    if is_active is not None:
        item.is_active = bool(is_active)
    append_audit(db, actor=actor, actor_platform=platform, actor_external_id=ext_id,
                 action="admin_update_method",
                 details={"id": item.id, "name": item.name, "requires_hash": item.requires_hash, "is_active": item.is_active})
    db.commit()
    db.refresh(item)
    return item


def admin_create_currency(
    db: Session, platform: str, ext_id: str, code: str, decimals: int | str, name: str = ""
) -> FinCurrency:
    actor = require_admin(db, platform, ext_id)
    clean_code = validate_currency_code(code)
    clean_dec = validate_decimals(decimals)
    if db.scalar(select(FinCurrency).where(FinCurrency.code == clean_code)) is not None:
        raise ValidationError(f"Валюта {clean_code} уже существует.")
    item = FinCurrency(code=clean_code, name=(name or "").strip(), decimals=clean_dec, is_active=True)
    db.add(item)
    db.flush()
    append_audit(db, actor=actor, actor_platform=platform, actor_external_id=ext_id,
                 action="admin_create_currency", details={"id": item.id, "code": clean_code, "decimals": clean_dec})
    db.commit()
    db.refresh(item)
    return item


def admin_update_currency(
    db: Session,
    platform: str,
    ext_id: str,
    item_id: int,
    *,
    decimals: int | str | None = None,
    name: str | None = None,
    is_active: bool | None = None,
) -> FinCurrency:
    actor = require_admin(db, platform, ext_id)
    item = db.get(FinCurrency, item_id)
    if item is None:
        raise NotFoundError("Валюта не найдена.")
    if decimals is not None:
        item.decimals = validate_decimals(decimals)
    if name is not None:
        item.name = name.strip()
    if is_active is not None:
        item.is_active = bool(is_active)
    append_audit(db, actor=actor, actor_platform=platform, actor_external_id=ext_id,
                 action="admin_update_currency",
                 details={"id": item.id, "code": item.code, "decimals": item.decimals, "is_active": item.is_active})
    db.commit()
    db.refresh(item)
    return item


def admin_create_urgency(
    db: Session, platform: str, ext_id: str, name: str, priority: int | str, *, is_urgent: bool = False
) -> FinUrgency:
    actor = require_admin(db, platform, ext_id)
    clean = _assert_unique_name(db, FinUrgency, name)
    try:
        prio = int(str(priority).strip())
    except ValueError:
        raise ValidationError("Приоритет должен быть целым числом (чем больше, тем выше в очереди).") from None
    item = FinUrgency(name=clean, priority=prio, is_urgent=bool(is_urgent), is_active=True)
    db.add(item)
    db.flush()
    append_audit(db, actor=actor, actor_platform=platform, actor_external_id=ext_id,
                 action="admin_create_urgency", details={"id": item.id, "name": clean, "priority": prio, "is_urgent": item.is_urgent})
    db.commit()
    db.refresh(item)
    return item


def admin_update_urgency(
    db: Session,
    platform: str,
    ext_id: str,
    item_id: int,
    *,
    name: str | None = None,
    priority: int | str | None = None,
    is_urgent: bool | None = None,
    is_active: bool | None = None,
) -> FinUrgency:
    actor = require_admin(db, platform, ext_id)
    item = db.get(FinUrgency, item_id)
    if item is None:
        raise NotFoundError("Уровень срочности не найден.")
    if name is not None:
        item.name = _assert_unique_name(db, FinUrgency, name, exclude_id=item_id)
    if priority is not None:
        try:
            item.priority = int(str(priority).strip())
        except ValueError:
            raise ValidationError("Приоритет должен быть целым числом.") from None
    if is_urgent is not None:
        item.is_urgent = bool(is_urgent)
    if is_active is not None:
        item.is_active = bool(is_active)
    append_audit(db, actor=actor, actor_platform=platform, actor_external_id=ext_id,
                 action="admin_update_urgency",
                 details={"id": item.id, "name": item.name, "priority": item.priority, "is_urgent": item.is_urgent, "is_active": item.is_active})
    db.commit()
    db.refresh(item)
    return item


def admin_create_user(
    db: Session,
    platform: str,
    ext_id: str,
    *,
    full_name: str,
    role: str = "requester",
    tg_user_id: str | None = None,
    slack_user_id: str | None = None,
    department_id: int | None = None,
    buyer_tag: str = "",
) -> FinUser:
    actor = require_admin(db, platform, ext_id)
    clean_name = require_non_empty_text(full_name, "ФИО", max_len=200)
    clean_role = (role or "requester").strip().lower()
    if clean_role not in CREATABLE_ROLES:
        raise ValidationError(
            "В боте можно добавить только заявителя. Роли fin_worker, admin и cfo задаются в fin_requests/privileged_users.py."
        )
    tg = validate_tg_id(tg_user_id)
    sl = validate_slack_id(slack_user_id)
    if not tg and not sl:
        raise ValidationError("Укажите хотя бы один ID: Telegram user_id или Slack user_id.")
    priv_tg, priv_sl = _configured_privileged_ids(PRIVILEGED_ROLES)
    if (tg and tg in priv_tg) or (sl and sl in priv_sl):
        raise ValidationError(
            "Этот Telegram/Slack ID принадлежит привилегированному пользователю из fin_requests/privileged_users.py."
        )
    if tg and db.scalar(select(FinUser).where(FinUser.tg_user_id == tg)) is not None:
        raise ValidationError(f"Пользователь с Telegram ID {tg} уже существует.")
    if sl and db.scalar(select(FinUser).where(FinUser.slack_user_id == sl)) is not None:
        raise ValidationError(f"Пользователь с Slack ID {sl} уже существует.")
    if department_id is not None:
        dept = db.get(FinDepartment, int(department_id))
        if dept is None:
            raise ValidationError("Отдел не найден.")
        if is_finance_department_name(dept.name):
            raise ValidationError("Нельзя назначить заявителя в финансовый отдел.")

    item = FinUser(
        full_name=clean_name,
        buyer_tag=(buyer_tag or "").strip()[:100],
        tg_user_id=tg,
        slack_user_id=sl,
        department_id=int(department_id) if department_id is not None else None,
        role=clean_role,
        is_active=True,
    )
    db.add(item)
    db.flush()
    append_audit(db, actor=actor, actor_platform=platform, actor_external_id=ext_id,
                 action="admin_create_user",
                 details={"user_id": item.id, "full_name": clean_name, "role": clean_role, "tg_user_id": tg, "slack_user_id": sl})
    db.commit()
    db.refresh(item)
    return item


def admin_update_user(
    db: Session,
    platform: str,
    ext_id: str,
    user_id: int,
    *,
    full_name: str | None = None,
    buyer_tag: str | None = None,
    tg_user_id: str | None = None,
    slack_user_id: str | None = None,
    department_id: int | None = None,
    clear_department: bool = False,
    role: str | None = None,
    is_active: bool | None = None,
) -> FinUser:
    actor = require_admin(db, platform, ext_id)
    item = db.get(FinUser, user_id)
    if item is None:
        raise NotFoundError("Пользователь не найден.")
    if is_locked_privileged_user(item):
        has_locked_change = any(
            v is not None for v in (full_name, buyer_tag, tg_user_id, slack_user_id, role, is_active)
        )
        if has_locked_change:
            raise ValidationError(
                "Пользователи с ролями admin, cfo и fin_worker задаются в fin_requests/privileged_users.py "
                "и не могут быть изменены, заблокированы или удалены через бота (кроме отдела)."
            )
    if role is not None:
        raise ValidationError(
            "Роль пользователя нельзя изменить в боте. Привилегированные роли задаются в fin_requests/privileged_users.py."
        )
    if full_name is not None:
        item.full_name = require_non_empty_text(full_name, "ФИО", max_len=200)
    if buyer_tag is not None:
        item.buyer_tag = "" if buyer_tag.strip() == "-" else buyer_tag.strip()[:100]
    priv_tg, priv_sl = _configured_privileged_ids(PRIVILEGED_ROLES)
    if tg_user_id is not None:
        tg = validate_tg_id(tg_user_id)
        if tg and tg in priv_tg:
            raise ValidationError(
                "Этот Telegram ID принадлежит привилегированному пользователю из fin_requests/privileged_users.py."
            )
        if tg and db.scalar(select(FinUser).where(FinUser.tg_user_id == tg, FinUser.id != user_id)) is not None:
            raise ValidationError(f"Telegram ID {tg} уже занят другим пользователем.")
        item.tg_user_id = tg
    if slack_user_id is not None:
        sl = validate_slack_id(slack_user_id)
        if sl and sl in priv_sl:
            raise ValidationError(
                "Этот Slack ID принадлежит привилегированному пользователю из fin_requests/privileged_users.py."
            )
        if sl and db.scalar(select(FinUser).where(FinUser.slack_user_id == sl, FinUser.id != user_id)) is not None:
            raise ValidationError(f"Slack ID {sl} уже занят другим пользователем.")
        item.slack_user_id = sl
    if clear_department:
        item.department_id = None
    elif department_id is not None:
        dept = db.get(FinDepartment, int(department_id))
        if dept is None:
            raise ValidationError("Отдел не найден.")
        if item.role == "requester" and is_finance_department_name(dept.name):
            raise ValidationError("Нельзя назначить заявителя в финансовый отдел.")
        item.department_id = dept.id
    if is_active is not None:
        item.is_active = bool(is_active)

    if not item.tg_user_id and not item.slack_user_id:
        raise ValidationError("У пользователя должен оставаться хотя бы один ID (TG или Slack).")

    append_audit(db, actor=actor, actor_platform=platform, actor_external_id=ext_id,
                 action="admin_update_user",
                 details={"user_id": item.id, "full_name": item.full_name, "role": item.role, "department_id": item.department_id, "is_active": item.is_active})
    db.commit()
    db.refresh(item)
    return item


def admin_delete_user(
    db: Session,
    platform: str,
    ext_id: str,
    user_id: int,
) -> dict[str, Any]:
    """Permanently delete a requester from the allowlist (Admin/CFO only).

    Privileged users (`admin`, `cfo`, `fin_worker`) cannot be deleted in the bot UI.
    Requesters with existing historical requests cannot be hard-deleted because
    `fin_requests.requester_user_id` is RESTRICT-protected.
    """
    actor = require_admin(db, platform, ext_id)
    item = db.get(FinUser, int(user_id))
    if item is None:
        raise NotFoundError("Пользователь не найден.")
    if is_locked_privileged_user(item):
        raise ValidationError(
            "Пользователи с ролями admin, cfo и fin_worker задаются в fin_requests/privileged_users.py "
            "и не могут быть удалены через бота."
        )

    req_count = db.scalar(
        select(func.count()).select_from(FinRequest).where(FinRequest.requester_user_id == item.id)
    ) or 0
    if req_count > 0:
        raise ValidationError(
            f"Нельзя полностью удалить «{item.full_name}»: за пользователем уже числится заявок: {req_count}. "
            "Заблокируйте его, чтобы сохранить историю заявок."
        )

    deleted_info = {
        "user_id": item.id,
        "full_name": item.full_name,
        "role": item.role,
        "tg_user_id": item.tg_user_id,
        "slack_user_id": item.slack_user_id,
    }

    if item.tg_user_id:
        db.execute(
            delete(FinDraft).where(
                FinDraft.platform == "telegram",
                FinDraft.external_user_id == item.tg_user_id,
            )
        )
    if item.slack_user_id:
        db.execute(
            delete(FinDraft).where(
                FinDraft.platform == "slack",
                FinDraft.external_user_id == item.slack_user_id,
            )
        )

    db.delete(item)
    append_audit(
        db,
        actor=actor,
        actor_platform=platform,
        actor_external_id=str(ext_id),
        action="admin_delete_user",
        details=deleted_info,
    )
    db.commit()
    return deleted_info


def compute_backoff_seconds(attempts: int) -> int:
    return min(300, 5 * (2 ** max(0, attempts - 1)))


def next_retry_iso(attempts: int) -> str:
    return (utcnow() + timedelta(seconds=compute_backoff_seconds(attempts))).replace(microsecond=0).isoformat()
