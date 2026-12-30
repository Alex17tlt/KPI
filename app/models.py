from __future__ import annotations

import uuid

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.engine.calendar import iso, utcnow

ROLES = ("admin", "founder", "employee", "viewer")
STATUSES = ("pending", "active", "disabled")


def now_iso() -> str:
    return iso(utcnow())


def new_id() -> str:
    return str(uuid.uuid4())


class Department(Base):
    __tablename__ = "departments"
    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(60), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    kpi_holder: Mapped[str] = mapped_column(String(200), default="")
    rules_json: Mapped[dict] = mapped_column(JSON)          # template for new months
    rules_version: Mapped[int] = mapped_column(Integer, default=1)
    request_queue_key: Mapped[str | None] = mapped_column(String(40), nullable=True, default=None)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso)
    updated_at: Mapped[str] = mapped_column(String(30), default=now_iso, onupdate=now_iso)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(200), default="")
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(20), default="employee")
    status: Mapped[str] = mapped_column(String(20), default="pending")
    department_id: Mapped[int | None] = mapped_column(ForeignKey("departments.id", ondelete="SET NULL"), nullable=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    session_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso)
    last_login_at: Mapped[str | None] = mapped_column(String(30), nullable=True)
    telegram_chat_id: Mapped[str | None] = mapped_column(String(32), unique=True, nullable=True)
    telegram_link_code: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)

    department: Mapped[Department | None] = relationship()

    @property
    def display_name(self) -> str:
        return self.full_name or self.email

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def is_founder(self) -> bool:
        return self.role in ("admin", "founder")


class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso)
    expires_at: Mapped[str] = mapped_column(String(30))
    used_at: Mapped[str | None] = mapped_column(String(30), nullable=True)


class RuleVersion(Base):
    """History of a department's rules template (manual edits, imports, LLM-assisted changes)."""
    __tablename__ = "rule_versions"
    __table_args__ = (UniqueConstraint("department_id", "version"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    rules_json: Mapped[dict] = mapped_column(JSON)
    reason: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(20), default="manual")   # seed | manual | import | llm
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso)


class MonthRecord(Base):
    __tablename__ = "month_records"
    __table_args__ = (UniqueConstraint("department_id", "month"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id", ondelete="CASCADE"), index=True)
    month: Mapped[str] = mapped_column(String(7))
    rules_json: Mapped[dict] = mapped_column(JSON)       # frozen snapshot for this month
    start_date: Mapped[str] = mapped_column(String(10))
    metrics_json: Mapped[dict] = mapped_column(JSON, default=dict)   # {key: {value, evidence}}
    closure_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # {at, by, note}
    revision: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso)
    updated_at: Mapped[str] = mapped_column(String(30), default=now_iso, onupdate=now_iso)

    department: Mapped[Department] = relationship()
    submissions: Mapped[list[TaskSubmission]] = relationship(
        back_populates="month_record", cascade="all, delete-orphan")
    reviews: Mapped[list[TaskReview]] = relationship(
        back_populates="month_record", cascade="all, delete-orphan", order_by="TaskReview.id")
    issues: Mapped[list[IssueRecord]] = relationship(
        back_populates="month_record", cascade="all, delete-orphan", order_by="IssueRecord.created_at")


class TaskSubmission(Base):
    __tablename__ = "task_submissions"
    __table_args__ = (UniqueConstraint("month_id", "task_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    month_id: Mapped[int] = mapped_column(ForeignKey("month_records.id", ondelete="CASCADE"), index=True)
    task_id: Mapped[str] = mapped_column(String(200))
    at: Mapped[str] = mapped_column(String(30))
    checks_json: Mapped[dict] = mapped_column(JSON)
    comment: Mapped[str] = mapped_column(Text, default="")
    attachment_url: Mapped[str | None] = mapped_column(String(1000), nullable=True, default=None)
    attachment_name: Mapped[str | None] = mapped_column(String(300), nullable=True, default=None)
    blocker_override: Mapped[bool] = mapped_column(Boolean, default=False)
    blocker_override_note: Mapped[str] = mapped_column(Text, default="")
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    by_name: Mapped[str] = mapped_column(String(200), default="")

    month_record: Mapped[MonthRecord] = relationship(back_populates="submissions")


class TaskReview(Base):
    """Founder's acceptance or decline of a scheduled-task submission (gates the KPI bonus)."""
    __tablename__ = "task_reviews"
    id: Mapped[int] = mapped_column(primary_key=True)
    month_id: Mapped[int] = mapped_column(ForeignKey("month_records.id", ondelete="CASCADE"), index=True)
    task_id: Mapped[str] = mapped_column(String(200))
    action: Mapped[str] = mapped_column(String(20))          # accepted | declined
    comment: Mapped[str] = mapped_column(Text, default="")
    snapshot_json: Mapped[dict] = mapped_column(JSON, default=dict)   # copy of a declined submission
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    by_name: Mapped[str] = mapped_column(String(200), default="")
    at: Mapped[str] = mapped_column(String(30), default=now_iso)

    month_record: Mapped[MonthRecord] = relationship(back_populates="reviews")


class CustomTask(Base):
    """One-off task assigned by the founder to a department. KPI impact is optional."""
    __tablename__ = "custom_tasks"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[str] = mapped_column(Text, default="")
    due_date: Mapped[str] = mapped_column(String(10))
    due_time: Mapped[str] = mapped_column(String(5), default="18:00")
    status: Mapped[str] = mapped_column(String(20), default="todo")   # todo | in_progress | accepted (submit auto-accepts) | submitted/declined (legacy)
    submitted_at: Mapped[str | None] = mapped_column(String(30), nullable=True)
    submitted_by: Mapped[str] = mapped_column(String(200), default="")
    employee_comment: Mapped[str] = mapped_column(Text, default="")
    review_comment: Mapped[str] = mapped_column(Text, default="")
    reviewed_at: Mapped[str | None] = mapped_column(String(30), nullable=True)
    reviewed_by: Mapped[str] = mapped_column(String(200), default="")
    kpi_impact: Mapped[bool] = mapped_column(Boolean, default=False)
    bonus_amount: Mapped[float] = mapped_column(default=0.0)      # + if done
    penalty_amount: Mapped[float] = mapped_column(default=0.0)    # - if not done
    attachment_url: Mapped[str | None] = mapped_column(String(1000), nullable=True, default=None)
    attachment_name: Mapped[str | None] = mapped_column(String(300), nullable=True, default=None)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso)
    updated_at: Mapped[str] = mapped_column(String(30), default=now_iso, onupdate=now_iso)


class StrategicTask(Base):
    """Long-running strategic task per department, with progress comments. KPI impact is optional."""
    __tablename__ = "strategic_tasks"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[str] = mapped_column(Text, default="")
    deadline: Mapped[str | None] = mapped_column(String(10), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="todo")   # todo | in_progress | done
    kpi_impact: Mapped[bool] = mapped_column(Boolean, default=False)
    bonus_amount: Mapped[float] = mapped_column(default=0.0)
    penalty_amount: Mapped[float] = mapped_column(default=0.0)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso)
    updated_at: Mapped[str] = mapped_column(String(30), default=now_iso, onupdate=now_iso)
    comments: Mapped[list[StrategicComment]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="StrategicComment.at")


class StrategicComment(Base):
    """Progress comment on a strategic task (employee or founder)."""
    __tablename__ = "strategic_comments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    task_id: Mapped[str] = mapped_column(ForeignKey("strategic_tasks.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    author_name: Mapped[str] = mapped_column(String(200), default="")
    body: Mapped[str] = mapped_column(Text)
    at: Mapped[str] = mapped_column(String(30), default=now_iso)

    task: Mapped[StrategicTask] = relationship(back_populates="comments")


class WorkItem(Base):
    """Work an employee records for the department (self-assigned or founder-assigned)."""
    __tablename__ = "work_items"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="todo")  # todo | in_progress | done
    deadline: Mapped[str | None] = mapped_column(String(10), nullable=True)
    attachment_url: Mapped[str | None] = mapped_column(String(1000), nullable=True, default=None)
    attachment_name: Mapped[str | None] = mapped_column(String(300), nullable=True, default=None)
    author_name: Mapped[str] = mapped_column(String(200), default="")
    assigned: Mapped[bool] = mapped_column(Boolean, default=False)   # set by a founder; the employee cannot edit/delete it
    submitted_at: Mapped[str | None] = mapped_column(String(30), nullable=True, default=None)
    submitted_by: Mapped[str] = mapped_column(String(200), default="")
    employee_comment: Mapped[str] = mapped_column(Text, default="")
    review_comment: Mapped[str] = mapped_column(Text, default="")
    reviewed_at: Mapped[str | None] = mapped_column(String(30), nullable=True, default=None)
    reviewed_by: Mapped[str] = mapped_column(String(200), default="")
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso)
    updated_at: Mapped[str] = mapped_column(String(30), default=now_iso, onupdate=now_iso)


class IssueRecord(Base):
    __tablename__ = "issues"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    month_id: Mapped[int] = mapped_column(ForeignKey("month_records.id", ondelete="CASCADE"), index=True)
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id", ondelete="CASCADE"), index=True)
    date: Mapped[str] = mapped_column(String(10))
    kind: Mapped[str] = mapped_column(String(30))
    severity: Mapped[str] = mapped_column(String(30))
    category: Mapped[str] = mapped_column(String(120), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    found_by: Mapped[str] = mapped_column(String(200), default="")
    found_by_owner: Mapped[bool] = mapped_column(Boolean, default=False)
    corrected_before_sending: Mapped[bool] = mapped_column(Boolean, default=False)
    repeat: Mapped[bool] = mapped_column(Boolean, default=False)
    analysis: Mapped[str] = mapped_column(Text, default="")
    analysis_at: Mapped[str | None] = mapped_column(String(30), nullable=True)
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso)
    voided: Mapped[bool] = mapped_column(Boolean, default=False)
    void_reason: Mapped[str] = mapped_column(Text, default="")
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    month_record: Mapped[MonthRecord] = relationship(back_populates="issues")


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    department_id: Mapped[int | None] = mapped_column(ForeignKey("departments.id", ondelete="SET NULL"), nullable=True, index=True)
    month: Mapped[str | None] = mapped_column(String(7), nullable=True)
    action: Mapped[str] = mapped_column(String(60))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_name: Mapped[str] = mapped_column(String(200), default="")
    at: Mapped[str] = mapped_column(String(30), default=now_iso, index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    revision: Mapped[int] = mapped_column(Integer, default=0)
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    department_id: Mapped[int | None] = mapped_column(ForeignKey("departments.id", ondelete="SET NULL"), nullable=True)
    kind: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text, default="")
    link: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso, index=True)
    read_at: Mapped[str | None] = mapped_column(String(30), nullable=True)


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    thread: Mapped[str] = mapped_column(String(36), index=True)
    department_id: Mapped[int | None] = mapped_column(ForeignKey("departments.id", ondelete="SET NULL"), nullable=True)
    role: Mapped[str] = mapped_column(String(20))          # user | assistant
    content: Mapped[str] = mapped_column(Text)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso)


class AccountRequest(Base):
    """Account request posted in a tracked Slack group and resolved in its thread."""
    __tablename__ = "account_requests"
    __table_args__ = (
        Index("idx_account_requests_channel_time", "channel_id", "created_at"),
        Index("idx_account_requests_handler_resolved", "handler_id", "resolved_at"),
    )
    channel_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    ts: Mapped[str] = mapped_column(String(32), primary_key=True)
    requester_id: Mapped[str] = mapped_column(String(32))
    handler_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    text: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[float] = mapped_column(Float, index=True)
    first_response_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    resolved_at: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    resolved_by: Mapped[str | None] = mapped_column(String(20), nullable=True)  # phrase | llm | reaction
    open_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_checked_reply_ts: Mapped[float | None] = mapped_column(Float, nullable=True)


class SlackChannelSync(Base):
    """Per-channel history scan watermark so restarts don't re-classify old messages."""
    __tablename__ = "slack_channel_sync"
    channel_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    last_scanned_ts: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[str] = mapped_column(String(30), default=now_iso, onupdate=now_iso)


class ReportBlocker(Base):
    """Configurable approval gate: a blocking department must approve before a target task can be submitted."""
    __tablename__ = "report_blockers"
    __table_args__ = (
        UniqueConstraint("target_department_id", "task_key", "blocker_department_id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    target_department_id: Mapped[int] = mapped_column(ForeignKey("departments.id", ondelete="CASCADE"), index=True)
    task_key: Mapped[str] = mapped_column(String(60))
    blocker_department_id: Mapped[int] = mapped_column(ForeignKey("departments.id", ondelete="CASCADE"), index=True)
    approval_text: Mapped[str] = mapped_column(Text)
    approval_time: Mapped[str] = mapped_column(String(5))         # HH:MM in target department timezone
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    slack_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    slack_target: Mapped[str] = mapped_column(String(100), default="")
    slack_remind_minutes: Mapped[int] = mapped_column(Integer, default=30)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso)
    updated_at: Mapped[str] = mapped_column(String(30), default=now_iso, onupdate=now_iso)

    target_department: Mapped[Department] = relationship(foreign_keys=[target_department_id])
    blocker_department: Mapped[Department] = relationship(foreign_keys=[blocker_department_id])


class ReportBlockerApproval(Base):
    """Daily approval ticked by a blocking department for a specific target task date."""
    __tablename__ = "report_blocker_approvals"
    __table_args__ = (
        UniqueConstraint("blocker_id", "task_date"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    blocker_id: Mapped[int] = mapped_column(ForeignKey("report_blockers.id", ondelete="CASCADE"), index=True)
    task_date: Mapped[str] = mapped_column(String(10))            # YYYY-MM-DD
    approved_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_by_name: Mapped[str] = mapped_column(String(200), default="")
    approved_at: Mapped[str] = mapped_column(String(30), default=now_iso)


class ReportBlockerReminder(Base):
    """Idempotency ledger: at most one Slack reminder per blocker rule per day."""
    __tablename__ = "report_blocker_reminders"
    __table_args__ = (
        UniqueConstraint("blocker_id", "task_date"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    blocker_id: Mapped[int] = mapped_column(ForeignKey("report_blockers.id", ondelete="CASCADE"), index=True)
    task_date: Mapped[str] = mapped_column(String(10))            # YYYY-MM-DD
    sent_at: Mapped[str] = mapped_column(String(30), default=now_iso)
    target: Mapped[str] = mapped_column(String(200), default="")



class FarmRequest(Base):
    """Structured farm_requests request submitted and fulfilled through the Telegram bot."""
    __tablename__ = "farm_requests"
    __table_args__ = (
        Index("idx_farm_requests_queue_created", "queue_key", "created_at"),
        Index("idx_farm_requests_queue_status", "queue_key", "status"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    queue_key: Mapped[str] = mapped_column(String(40), index=True, default="farm_requests")
    department_id: Mapped[int | None] = mapped_column(
        ForeignKey("departments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(20), index=True, default="new")  # new | in_progress | done | cancelled

    requester_tg_id: Mapped[str] = mapped_column(String(32), index=True)
    requester_tg_chat_id: Mapped[str] = mapped_column(String(32))
    requester_name: Mapped[str] = mapped_column(String(200), default="")
    operator_tg_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    operator_name: Mapped[str] = mapped_column(String(200), default="")

    # Denormalized typed fields for fast SQL filtering & analytics
    request_kind: Mapped[str] = mapped_column(String(30), index=True, default="")  # "" / standard | issue_soc | issue_bm | issue_account | issue_fan_page | issue_setup | unban
    tag: Mapped[str] = mapped_column(String(120), index=True, default="")
    consumable_type: Mapped[str] = mapped_column(String(20), index=True, default="")  # avtik | log | bm3 (legacy: logs | autoregs)
    priority: Mapped[str] = mapped_column(String(20), index=True, default="normal")   # normal | urgent
    needs_new_soc: Mapped[bool] = mapped_column(Boolean, default=False)
    ad_accounts_count: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[float | None] = mapped_column(Float, nullable=True)

    creation_data_json: Mapped[dict] = mapped_column(JSON, default=dict)
    completion_data_json: Mapped[dict] = mapped_column(JSON, default=dict)
    cancel_reason: Mapped[str] = mapped_column(Text, default="")

    requester_tg_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    operator_tg_chat_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    operator_tg_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    created_at: Mapped[float] = mapped_column(Float, index=True)
    taken_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    resolved_at: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    updated_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class FarmSocialAccount(Base):
    """Social account ("кинг" / соц) issued to a requester for reuse in account requests."""
    __tablename__ = "farm_social_accounts"
    __table_args__ = (
        Index("idx_farm_social_owner_active", "owner_tg_id", "active"),
        Index("idx_farm_social_tag_active", "owner_tag", "active"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300), index=True)
    bm_id: Mapped[str] = mapped_column(String(120), default="")
    owner_tg_id: Mapped[str] = mapped_column(String(32), index=True, default="")
    owner_tag: Mapped[str] = mapped_column(String(120), index=True, default="")
    operator_tg_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    operator_name: Mapped[str] = mapped_column(String(200), default="")
    source_request_id: Mapped[int | None] = mapped_column(
        ForeignKey("farm_requests.id", ondelete="SET NULL"), nullable=True, index=True
    )
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[float] = mapped_column(Float, index=True, default=0.0)
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)


class FarmAdAccount(Base):
    """Normalized ad account produced by a completed request (tracks owner, status, spend, NocoDB sync)."""
    __tablename__ = "farm_ad_accounts"
    __table_args__ = (
        Index("idx_farm_ad_accounts_requester", "requester_tg_id", "issued_at"),
        Index("idx_farm_ad_accounts_tag", "requester_tag", "issued_at"),
        Index("idx_farm_ad_accounts_operator", "operator_tg_id", "issued_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    request_id: Mapped[int | None] = mapped_column(
        ForeignKey("farm_requests.id", ondelete="SET NULL"), nullable=True, index=True
    )
    social_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("farm_social_accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    social_name: Mapped[str] = mapped_column(String(300), default="")
    bm_id: Mapped[str] = mapped_column(String(120), default="")
    card_number: Mapped[str] = mapped_column(String(64), default="", index=True)

    requester_tg_id: Mapped[str] = mapped_column(String(32), index=True, default="")
    requester_name: Mapped[str] = mapped_column(String(200), default="")
    requester_tag: Mapped[str] = mapped_column(String(120), index=True, default="")
    operator_tg_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    operator_name: Mapped[str] = mapped_column(String(200), default="")

    status: Mapped[str] = mapped_column(String(30), index=True, default="active")  # active | banned | unban_requested | unknown
    nocodb_raw_status: Mapped[str] = mapped_column(String(80), default="")
    spend: Mapped[float | None] = mapped_column(Float, nullable=True)       # Спенд баер
    farm_spend: Mapped[float | None] = mapped_column(Float, nullable=True)  # Спенд фарм
    spend_currency: Mapped[str] = mapped_column(String(16), default="$")
    spend_synced_at: Mapped[float | None] = mapped_column(Float, nullable=True)

    card_spend: Mapped[float | None] = mapped_column(Float, nullable=True)  # Спенд по карте (eCards API)
    card_spend_currency: Mapped[str] = mapped_column(String(16), default="$")
    card_spend_synced_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    ecards_card_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    nocodb_record_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    nocodb_sync_status: Mapped[str] = mapped_column(String(20), index=True, default="skipped")  # pending | synced | failed | skipped
    nocodb_sync_error: Mapped[str] = mapped_column(Text, default="")

    issued_at: Mapped[float] = mapped_column(Float, index=True, default=0.0)
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)


class FarmRequestTgUser(Base):
    """Persistent Telegram profile for farm_requests requesters (tag + preferred operator)."""
    __tablename__ = "farm_requests_tg_users"
    tg_user_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tag: Mapped[str] = mapped_column(String(120), default="")
    preferred_operator_tg_id: Mapped[str] = mapped_column(String(32), default="")
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)


class FarmRequestTgSession(Base):
    """Persistent multi-step wizard state for the farm_requests Telegram bot."""
    __tablename__ = "farm_requests_tg_sessions"
    tg_user_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    chat_id: Mapped[str] = mapped_column(String(32))
    flow: Mapped[str] = mapped_column(String(20))   # create | complete | cancel | onboard | change_tag | change_operator
    step: Mapped[str] = mapped_column(String(40))
    target_request_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    draft_json: Mapped[dict] = mapped_column(JSON, default=dict)
    prompt_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[float] = mapped_column(Float)


class RequestShareLink(Base):
    """Read-only magic link for external stakeholders or a specific farm requester to inspect request stats."""
    __tablename__ = "request_share_links"
    id: Mapped[int] = mapped_column(primary_key=True)
    queue_key: Mapped[str] = mapped_column(String(40), index=True)
    requester_tg_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True, default=None)
    label: Mapped[str] = mapped_column(String(200), default="")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    token_raw: Mapped[str | None] = mapped_column(String(200), nullable=True, default=None)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso)
    expires_at: Mapped[str | None] = mapped_column(String(30), nullable=True)
    revoked_at: Mapped[str | None] = mapped_column(String(30), nullable=True)
    last_used_at: Mapped[str | None] = mapped_column(String(30), nullable=True)


class RequestAnalysis(Base):
    """Saved LLM review of buying requests for one inclusive date range."""
    __tablename__ = "request_analyses"
    __table_args__ = (UniqueConstraint("date_from", "date_to", name="uq_request_analyses_period"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    date_from: Mapped[str] = mapped_column(String(10), index=True)
    date_to: Mapped[str] = mapped_column(String(10), index=True)
    range_label: Mapped[str] = mapped_column(String(80), default="")
    result_text: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(120), default="")
    request_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[str] = mapped_column(String(30), default=now_iso)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

