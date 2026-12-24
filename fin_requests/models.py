from __future__ import annotations

from sqlalchemy import (
    JSON,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from fin_requests.db import FinBase
from fin_requests.validation import utcnow_iso

# Roles:
#   requester  - can create & view own requests (TG and/or Slack)
#   fin_worker - can handle requests in TG (+ create own requests)
#   cfo        - same full abilities as admin (per project decision)
#   admin      - full admin panel + financial handling
FIN_ROLES = ("requester", "fin_worker", "cfo", "admin")
# The only role the bot admin panel may create. Privileged roles come from privileged_users.py.
CREATABLE_ROLES = ("requester",)
PRIVILEGED_ROLES = frozenset({"fin_worker", "cfo", "admin"})
HANDLER_ROLES = frozenset({"fin_worker", "cfo", "admin"})
ADMIN_ROLES = frozenset({"cfo", "admin"})

ROLE_LABELS = {
    "requester": "Заявитель",
    "fin_worker": "Финсотрудник",
    "cfo": "CFO (полный доступ)",
    "admin": "Администратор",
}

# Statuses (exact 5 states from TZ section 5)
STATUS_QUEUED = "QUEUED"
STATUS_IN_PROGRESS = "IN_PROGRESS"
STATUS_POSTPONED = "POSTPONED"
STATUS_COMPLETED = "COMPLETED"
STATUS_CANCELED = "CANCELED"

ALL_STATUSES = (
    STATUS_QUEUED,
    STATUS_IN_PROGRESS,
    STATUS_POSTPONED,
    STATUS_COMPLETED,
    STATUS_CANCELED,
)

TERMINAL_STATUSES = frozenset({STATUS_COMPLETED, STATUS_CANCELED})
EDITABLE_STATUSES = frozenset({STATUS_QUEUED, STATUS_POSTPONED})

STATUS_LABELS = {
    STATUS_QUEUED: "В очереди",
    STATUS_IN_PROGRESS: "В работе",
    STATUS_POSTPONED: "Отложенные",
    STATUS_COMPLETED: "Выполненные",
    STATUS_CANCELED: "Отмененные",
}

STATUS_SHEET_NAMES = {
    STATUS_QUEUED: "В очереди",
    STATUS_IN_PROGRESS: "В работе",
    STATUS_POSTPONED: "Отложенные",
    STATUS_COMPLETED: "Выполненные",
    STATUS_CANCELED: "Отмененные",
}

ALL_REQUESTS_SHEET_NAME = "Все заявки"

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    STATUS_QUEUED: frozenset({STATUS_IN_PROGRESS, STATUS_POSTPONED, STATUS_CANCELED}),
    STATUS_IN_PROGRESS: frozenset({STATUS_COMPLETED, STATUS_POSTPONED, STATUS_QUEUED, STATUS_CANCELED}),
    STATUS_POSTPONED: frozenset({STATUS_QUEUED, STATUS_IN_PROGRESS, STATUS_CANCELED}),
    STATUS_COMPLETED: frozenset(),
    STATUS_CANCELED: frozenset(),
}


class FinDepartment(FinBase):
    __tablename__ = "fin_departments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso)


class FinExpenseCategory(FinBase):
    __tablename__ = "fin_expense_categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso)


class FinPaymentMethod(FinBase):
    __tablename__ = "fin_payment_methods"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    requires_hash: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso)


class FinCurrency(FinBase):
    __tablename__ = "fin_currencies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(100), default="")
    decimals: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso)


class FinUrgency(FinBase):
    __tablename__ = "fin_urgencies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    priority: Mapped[int] = mapped_column(Integer, default=10, nullable=False)  # higher = more urgent
    is_urgent: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso)


class FinUser(FinBase):
    __tablename__ = "fin_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    full_name: Mapped[str] = mapped_column(String(200))
    buyer_tag: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    tg_user_id: Mapped[str | None] = mapped_column(String(32), unique=True, nullable=True, index=True)
    slack_user_id: Mapped[str | None] = mapped_column(String(32), unique=True, nullable=True, index=True)
    department_id: Mapped[int | None] = mapped_column(
        ForeignKey("fin_departments.id", ondelete="SET NULL"), nullable=True
    )
    role: Mapped[str] = mapped_column(String(20), default="requester", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso)

    department: Mapped[FinDepartment | None] = relationship()

    @property
    def is_fin_handler(self) -> bool:
        return self.is_active and self.role in HANDLER_ROLES

    @property
    def is_admin(self) -> bool:
        return self.is_active and self.role in ADMIN_ROLES


class FinWorkerRouting(FinBase):
    """Admin/CFO toggle controlling whether a handler (fin_worker, cfo, admin) receives request notifications."""
    __tablename__ = "fin_worker_routing"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("fin_users.id", ondelete="CASCADE"), primary_key=True
    )
    receives_requests: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    updated_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso, nullable=False)


class FinSequence(FinBase):
    """Monotonic sequence counter for human-readable request IDs (e.g. FIN-0001)."""
    __tablename__ = "fin_sequences"

    name: Mapped[str] = mapped_column(String(50), primary_key=True)
    value: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class FinRequest(FinBase):
    __tablename__ = "fin_requests"
    __table_args__ = (
        Index("idx_fin_requests_status_prio", "status", "urgency_priority", "created_at"),
        Index("idx_fin_requests_assignee_status", "assignee_user_id", "status"),
        Index("idx_fin_requests_requester", "requester_user_id", "created_at"),
        Index("idx_fin_requests_hash", "payment_hash"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # e.g. FIN-0001
    status: Mapped[str] = mapped_column(String(20), default=STATUS_QUEUED, nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)

    # Source channel where requester submitted & receives private updates
    source_platform: Mapped[str] = mapped_column(String(20), nullable=False)  # telegram | slack
    source_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    source_chat_id: Mapped[str] = mapped_column(String(64), nullable=False)

    # Requester snapshot (immutable after confirmation)
    requester_user_id: Mapped[int] = mapped_column(ForeignKey("fin_users.id", ondelete="RESTRICT"), index=True)
    requester_name: Mapped[str] = mapped_column(String(200), nullable=False)
    buyer_tag: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    department_id: Mapped[int | None] = mapped_column(
        ForeignKey("fin_departments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    department_name: Mapped[str] = mapped_column(String(200), nullable=False)

    # Request fields (editable by requester only in QUEUED / POSTPONED)
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("fin_expense_categories.id", ondelete="SET NULL"), nullable=True, index=True
    )
    category_name: Mapped[str] = mapped_column(String(200), nullable=False)
    method_id: Mapped[int | None] = mapped_column(
        ForeignKey("fin_payment_methods.id", ondelete="SET NULL"), nullable=True
    )
    method_name: Mapped[str] = mapped_column(String(200), nullable=False)
    requires_hash: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    amount_str: Mapped[str] = mapped_column(String(40), nullable=False)
    currency_code: Mapped[str] = mapped_column(String(16), nullable=False)
    currency_decimals: Mapped[int] = mapped_column(Integer, default=2, nullable=False)

    # Management USD equivalent (intentionally NULL until CFO finalizes FX policy)
    converted_usd: Mapped[str | None] = mapped_column(String(40), nullable=True)
    fx_rate: Mapped[str | None] = mapped_column(String(40), nullable=True)
    fx_source: Mapped[str | None] = mapped_column(String(100), nullable=True)
    fx_at: Mapped[str | None] = mapped_column(String(40), nullable=True)

    requisites: Mapped[str] = mapped_column(Text, nullable=False)
    requester_comment: Mapped[str] = mapped_column(Text, nullable=False)

    urgency_id: Mapped[int | None] = mapped_column(
        ForeignKey("fin_urgencies.id", ondelete="SET NULL"), nullable=True
    )
    urgency_name: Mapped[str] = mapped_column(String(100), nullable=False)
    urgency_priority: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    is_urgent: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # Assignment & processing
    assignee_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("fin_users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    assignee_name: Mapped[str] = mapped_column(String(200), default="", nullable=False)

    # Completion / actual payment
    fact_amount_str: Mapped[str | None] = mapped_column(String(40), nullable=True)
    actual_currency_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    amount_diff_reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    payment_hash: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    payment_attachment_ref: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    completion_comment: Mapped[str] = mapped_column(Text, default="", nullable=False)

    # Postpone & cancel
    postpone_reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    postpone_until: Mapped[str | None] = mapped_column(String(10), nullable=True)  # YYYY-MM-DD
    postpone_reminded_for: Mapped[str | None] = mapped_column(String(10), nullable=True)
    cancel_reason: Mapped[str] = mapped_column(Text, default="", nullable=False)

    # Future extensibility
    extra_data: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)

    # Timestamps (UTC ISO strings, displayed & exported in Europe/Moscow)
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, nullable=False)
    accepted_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    paid_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    completed_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    canceled_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso, nullable=False)

    # Sync metadata (not exported as columns)
    sheet_synced_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sheet_last_error: Mapped[str] = mapped_column(Text, default="", nullable=False)


class FinDraft(FinBase):
    """Persistent multi-step form / wizard state (never exported to Sheets)."""
    __tablename__ = "fin_drafts"
    __table_args__ = (
        UniqueConstraint("platform", "external_user_id", name="uq_fin_draft_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    platform: Mapped[str] = mapped_column(String(20), nullable=False)
    external_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    chat_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    # create | edit | complete | postpone | cancel | return_queue | reassign | search | admin
    step: Mapped[str] = mapped_column(String(60), nullable=False)
    target_request_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    target_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    payload_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso)


class FinRequestCard(FinBase):
    """Tracks every sent bot card so status changes update requester & fin cards in place."""
    __tablename__ = "fin_request_cards"
    __table_args__ = (
        UniqueConstraint("request_id", "platform", "chat_id", "message_id", name="uq_fin_card"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[str] = mapped_column(
        ForeignKey("fin_requests.id", ondelete="CASCADE"), nullable=False, index=True
    )
    platform: Mapped[str] = mapped_column(String(20), nullable=False)  # telegram | slack
    chat_id: Mapped[str] = mapped_column(String(64), nullable=False)
    message_id: Mapped[str] = mapped_column(String(64), nullable=False)  # TG message_id or Slack ts
    card_role: Mapped[str] = mapped_column(String(20), nullable=False)  # requester | fin_worker
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("fin_users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso)


class FinAuditLog(FinBase):
    """Append-only audit trail for every request transition, admin edit, and CFO action."""
    __tablename__ = "fin_audit_log"
    __table_args__ = (
        Index("idx_fin_audit_request", "request_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    actor_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor_platform: Mapped[str] = mapped_column(String(20), default="system", nullable=False)
    actor_external_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    actor_name: Mapped[str] = mapped_column(String(200), default="system", nullable=False)
    action: Mapped[str] = mapped_column(String(60), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    details_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, nullable=False)


class FinIdempotencyKey(FinBase):
    """Prevents duplicate request creation or double-delivered actions."""
    __tablename__ = "fin_idempotency_keys"

    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    result_ref: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, nullable=False)


class FinOutbox(FinBase):
    """Durable retry queue for Google Sheets syncs, card refreshes, and private notifications."""
    __tablename__ = "fin_outbox"
    __table_args__ = (
        Index("idx_fin_outbox_pending", "status", "next_run_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    # sheet_sync | notify_fin_new | notify_fin_edited | notify_requester_status | notify_requester_completed
    # | notify_requester_canceled | notify_fin_postpone_due | refresh_cards | alert_admins
    request_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    dedup_key: Mapped[str | None] = mapped_column(String(160), unique=True, nullable=True)
    payload_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)  # pending | done | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    alerted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    next_run_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, nullable=False)
    last_error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso, nullable=False)
