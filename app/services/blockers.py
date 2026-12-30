"""Configurable daily-report blockers: approval gates before a task can be submitted, plus Slack reminders."""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import log_action
from app.config import settings
from app.db import SessionLocal
from app.engine import generate_tasks, local_date, parse_date, try_parse_ts, utcnow
from app.engine.calendar import TIME_RE, at_local, month_of
from app.engine.schema import Rules
from app.models import (Department, MonthRecord, ReportBlocker, ReportBlockerApproval,
                        ReportBlockerReminder, TaskSubmission, User, now_iso)
from app.services.departments import department_rules
from app.services.months import find_month, rules_of

log = logging.getLogger("kpi.blockers")

REMINDER_POLL_SECONDS = 60
_SLACK_ID_RE = re.compile(r"^[UCDG][A-Z0-9]+$")
_task: asyncio.Task | None = None


def task_key_of(task_id: str) -> str:
    """Extract template key from 'prefix:date_or_month:tpl.key'."""
    parts = (task_id or "").split(":", 2)
    return parts[2] if len(parts) == 3 else task_id


def blocker_deadline_for(blocker: ReportBlocker, task_date: date, tz_name: str) -> datetime:
    return at_local(task_date, blocker.approval_time, tz_name)


@dataclass
class BlockerItem:
    blocker: ReportBlocker
    dept_name: str
    dept_slug: str
    approval: ReportBlockerApproval | None
    deadline: datetime
    past_deadline: bool


@dataclass
class TaskBlockerState:
    items: list[BlockerItem] = field(default_factory=list)

    @property
    def has_blockers(self) -> bool:
        return bool(self.items)

    @property
    def all_approved(self) -> bool:
        return all(item.approval is not None for item in self.items)

    @property
    def missing_items(self) -> list[BlockerItem]:
        return [item for item in self.items if item.approval is None]

    @property
    def missing_names(self) -> list[str]:
        return [item.dept_name for item in self.missing_items]

    @property
    def blocked(self) -> bool:
        """True if at least one unapproved blocker has not yet reached its deadline."""
        return any(not item.past_deadline for item in self.missing_items)

    @property
    def override_required(self) -> bool:
        """True if unapproved blockers exist and every unapproved blocker's deadline has passed."""
        missing = self.missing_items
        return bool(missing) and all(item.past_deadline for item in missing)


@dataclass
class WorkspaceBlockerRequest:
    blocker: ReportBlocker
    target_dept: Department
    task_date: str
    task_title: str
    task_time: str
    deadline: datetime
    past_deadline: bool
    approval: ReportBlockerApproval | None
    locked: bool
    is_today: bool


@dataclass
class TodayBlockerStatus:
    blocker: ReportBlocker
    blocker_dept: Department
    task_title: str
    task_time: str
    task_date: str | None
    approval: ReportBlockerApproval | None
    submitted: bool
    past_deadline: bool
    deadline_after_report: bool
    reminder_sent_at: str | None


def _active_blockers_for(db: Session, target_department_id: int) -> list[tuple[ReportBlocker, Department]]:
    rows = db.execute(
        select(ReportBlocker, Department)
        .join(Department, ReportBlocker.blocker_department_id == Department.id)
        .where(
            ReportBlocker.target_department_id == target_department_id,
            ReportBlocker.enabled.is_(True),
            Department.active.is_(True),
        )
        .order_by(ReportBlocker.task_key, ReportBlocker.approval_time, ReportBlocker.id)
    ).all()
    return list(rows)


def blocker_map_for_tasks(
    db: Session,
    target_department_id: int,
    tasks,
    tz_name: str,
    *,
    now: datetime | None = None,
) -> dict[str, TaskBlockerState]:
    """Batch-load blocker states keyed by task.id for a department's tasks."""
    if not tasks:
        return {}
    now = now or utcnow()
    rows = _active_blockers_for(db, target_department_id)
    if not rows:
        return {}

    by_key: dict[str, list[tuple[ReportBlocker, Department]]] = {}
    blocker_ids: list[int] = []
    for b, bdept in rows:
        by_key.setdefault(b.task_key, []).append((b, bdept))
        blocker_ids.append(b.id)

    task_dates = {t.date.isoformat() for t in tasks}
    approvals: dict[tuple[int, str], ReportBlockerApproval] = {}
    if blocker_ids and task_dates:
        for app_row in db.scalars(
            select(ReportBlockerApproval).where(
                ReportBlockerApproval.blocker_id.in_(blocker_ids),
                ReportBlockerApproval.task_date.in_(task_dates),
            )
        ):
            approvals[(app_row.blocker_id, app_row.task_date)] = app_row

    result: dict[str, TaskBlockerState] = {}
    for task in tasks:
        matching = by_key.get(task_key_of(task.id))
        if not matching:
            continue
        date_iso = task.date.isoformat()
        items = []
        for b, bdept in matching:
            deadline = blocker_deadline_for(b, task.date, tz_name)
            items.append(
                BlockerItem(
                    blocker=b,
                    dept_name=bdept.name,
                    dept_slug=bdept.slug,
                    approval=approvals.get((b.id, date_iso)),
                    deadline=deadline,
                    past_deadline=now > deadline,
                )
            )
        result[task.id] = TaskBlockerState(items=items)
    return result


def evaluate_task_blockers(
    db: Session,
    target_department_id: int,
    task,
    tz_name: str,
    *,
    now: datetime | None = None,
) -> TaskBlockerState:
    return blocker_map_for_tasks(db, target_department_id, [task], tz_name, now=now).get(
        task.id, TaskBlockerState()
    )


def _find_task_for_date(rec: MonthRecord, rules: Rules, task_key: str, target_date: date):
    for t in generate_tasks(rec.month, rules, rec.start_date):
        if t.date == target_date and task_key_of(t.id) == task_key:
            return t
    return None


def workspace_blocker_requests(
    db: Session,
    blocker_dept: Department,
    *,
    now: datetime | None = None,
) -> list[WorkspaceBlockerRequest]:
    """Return active blocker items that `blocker_dept` needs to approve (today + unsubmitted overdue days)."""
    now = now or utcnow()
    rows = db.execute(
        select(ReportBlocker, Department)
        .join(Department, ReportBlocker.target_department_id == Department.id)
        .where(
            ReportBlocker.blocker_department_id == blocker_dept.id,
            ReportBlocker.enabled.is_(True),
            Department.active.is_(True),
        )
        .order_by(ReportBlocker.approval_time, Department.name, ReportBlocker.id)
    ).all()
    if not rows:
        return []

    blocker_ids = [b.id for b, _ in rows]
    all_approvals = {
        (a.blocker_id, a.task_date): a
        for a in db.scalars(
            select(ReportBlockerApproval).where(ReportBlockerApproval.blocker_id.in_(blocker_ids))
        )
    }

    requests: list[WorkspaceBlockerRequest] = []
    # Cache per target department's current month tasks & submissions.
    target_cache: dict[int, tuple[MonthRecord | None, Rules | None, date, dict[str, TaskSubmission], list]] = {}
    for b, tdept in rows:
        if tdept.id not in target_cache:
            tpl_rules = department_rules(tdept)
            today = local_date(now, tpl_rules.timezone)
            rec = find_month(db, tdept.id, month_of(today))
            if rec is None:
                target_cache[tdept.id] = (None, tpl_rules, today, {}, [])
            else:
                r_rules = rules_of(rec)
                today = local_date(now, r_rules.timezone)
                subs = {s.task_id: s for s in rec.submissions}
                tasks = generate_tasks(rec.month, r_rules, rec.start_date)
                target_cache[tdept.id] = (rec, r_rules, today, subs, tasks)

        rec, r_rules, today, subs, tasks = target_cache[tdept.id]
        if rec is None or rec.closure_json or r_rules is None:
            continue

        created_dt = try_parse_ts(b.created_at)
        created_day = local_date(created_dt, r_rules.timezone) if created_dt else None
        for task in tasks:
            if task_key_of(task.id) != b.task_key:
                continue
            if task.date > today:
                continue
            date_iso = task.date.isoformat()
            is_today = task.date == today
            submitted = task.id in subs
            # Show today's item (even if submitted, locked), and past days only since the blocker existed while unsubmitted.
            if not is_today and (submitted or (created_day is not None and task.date < created_day)):
                continue
            deadline = blocker_deadline_for(b, task.date, r_rules.timezone)
            requests.append(
                WorkspaceBlockerRequest(
                    blocker=b,
                    target_dept=tdept,
                    task_date=date_iso,
                    task_title=task.title,
                    task_time=task.time,
                    deadline=deadline,
                    past_deadline=now > deadline,
                    approval=all_approvals.get((b.id, date_iso)),
                    locked=submitted,
                    is_today=is_today,
                )
            )

    requests.sort(key=lambda x: (not x.is_today, x.approval is not None, x.deadline, x.target_dept.name))
    return requests


def today_blocker_statuses(
    db: Session,
    target_dept: Department,
    *,
    now: datetime | None = None,
) -> list[TodayBlockerStatus]:
    """Return today's approval & reminder status for every blocker configured on `target_dept`."""
    now = now or utcnow()
    rows = db.execute(
        select(ReportBlocker, Department)
        .join(Department, ReportBlocker.blocker_department_id == Department.id)
        .where(ReportBlocker.target_department_id == target_dept.id)
        .order_by(ReportBlocker.task_key, ReportBlocker.approval_time, ReportBlocker.id)
    ).all()
    if not rows:
        return []

    tpl_rules = department_rules(target_dept)
    today = local_date(now, tpl_rules.timezone)
    rec = find_month(db, target_dept.id, month_of(today))
    rules = rules_of(rec) if rec else tpl_rules
    today = local_date(now, rules.timezone)
    today_iso = today.isoformat()
    subs = {s.task_id: s for s in rec.submissions} if rec else {}
    tasks = generate_tasks(rec.month, rules, rec.start_date) if rec else []
    tpl_tasks = {t.key: t for t in rules.tasks}

    blocker_ids = [b.id for b, _ in rows]
    approvals = {
        a.blocker_id: a
        for a in db.scalars(
            select(ReportBlockerApproval).where(
                ReportBlockerApproval.blocker_id.in_(blocker_ids),
                ReportBlockerApproval.task_date == today_iso,
            )
        )
    }
    reminders = {
        r.blocker_id: r
        for r in db.scalars(
            select(ReportBlockerReminder).where(
                ReportBlockerReminder.blocker_id.in_(blocker_ids),
                ReportBlockerReminder.task_date == today_iso,
            )
        )
    }

    out: list[TodayBlockerStatus] = []
    for b, bdept in rows:
        task = next((t for t in tasks if t.date == today and task_key_of(t.id) == b.task_key), None)
        tpl = tpl_tasks.get(b.task_key)
        task_title = task.title if task else (tpl.title if tpl else b.task_key)
        if task:
            task_time = task.time
        elif tpl:
            try:
                task_time = rules.resolve_time(tpl.time)
            except ValueError:
                task_time = ""
        else:
            task_time = ""
        deadline_after = bool(task_time and b.approval_time >= task_time)
        deadline = blocker_deadline_for(b, today, rules.timezone)
        rem = reminders.get(b.id)
        out.append(
            TodayBlockerStatus(
                blocker=b,
                blocker_dept=bdept,
                task_title=task_title,
                task_time=task_time,
                task_date=today_iso if task else None,
                approval=approvals.get(b.id),
                submitted=bool(task and task.id in subs),
                past_deadline=now > deadline,
                deadline_after_report=deadline_after,
                reminder_sent_at=rem.sent_at if rem else None,
            )
        )
    return out


# ── validation & CRUD ─────────────────────────────────────────────────────────
def _validate_blocker_fields(db: Session, target_dept: Department, form: dict, *, exclude_id: int | None = None):
    raw_blocker_dept = (form.get("blocker_department_id") or "").strip()
    if not raw_blocker_dept.isdigit():
        raise ValueError("Выберите блокирующий отдел.")
    blocker_dept_id = int(raw_blocker_dept)
    blocker_dept = db.get(Department, blocker_dept_id)
    if blocker_dept is None or not blocker_dept.active:
        raise ValueError("Блокирующий отдел не найден или в архиве.")
    if blocker_dept.id == target_dept.id:
        raise ValueError("Отдел не может блокировать сам себя.")

    task_key = (form.get("task_key") or "").strip()
    rules = department_rules(target_dept)
    valid_keys = {t.key for t in rules.tasks}
    if not task_key or task_key not in valid_keys:
        raise ValueError("Выберите задачу отдела из списка.")

    approval_text = (form.get("approval_text") or "").strip()
    if not approval_text:
        raise ValueError("Укажите текст подтверждения для чекбокса.")
    if len(approval_text) > 1000:
        raise ValueError("Текст подтверждения: не более 1000 символов.")

    approval_time = (form.get("approval_time") or "").strip()
    if not TIME_RE.match(approval_time):
        raise ValueError("Время подтверждения: нужен формат ЧЧ:ММ.")

    enabled = form.get("enabled") in ("on", "1", "true", "yes")
    slack_enabled = form.get("slack_enabled") in ("on", "1", "true", "yes")

    raw_minutes = (form.get("slack_remind_minutes") or "30").strip()
    try:
        remind_minutes = int(raw_minutes)
    except ValueError:
        raise ValueError("За сколько минут напоминать: нужно целое число.") from None
    if not 1 <= remind_minutes <= 720:
        raise ValueError("За сколько минут напоминать: от 1 до 720.")

    slack_target = (form.get("slack_target") or "").strip()
    if slack_target:
        parts = [p.strip().upper() for p in slack_target.split(",") if p.strip()]
        for part in parts:
            if not _SLACK_ID_RE.match(part):
                raise ValueError("Slack ID должен начинаться с U, C, G или D (например, U0123ABC или C0123XYZ).")
        slack_target = ",".join(dict.fromkeys(parts))
        if len(slack_target) > 100:
            raise ValueError("Поле Slack ID: не более 100 символов.")

    dup_q = select(ReportBlocker.id).where(
        ReportBlocker.target_department_id == target_dept.id,
        ReportBlocker.task_key == task_key,
        ReportBlocker.blocker_department_id == blocker_dept.id,
    )
    if exclude_id is not None:
        dup_q = dup_q.where(ReportBlocker.id != exclude_id)
    if db.scalar(dup_q):
        raise ValueError("Этот отдел уже добавлен как блокер для выбранной задачи.")

    return {
        "blocker_department": blocker_dept,
        "task_key": task_key,
        "approval_text": approval_text,
        "approval_time": approval_time,
        "enabled": enabled,
        "slack_enabled": slack_enabled,
        "slack_remind_minutes": remind_minutes,
        "slack_target": slack_target,
    }


def create_blocker(db: Session, target_dept: Department, actor: User, form: dict) -> ReportBlocker:
    data = _validate_blocker_fields(db, target_dept, form)
    bdept = data.pop("blocker_department")
    blocker = ReportBlocker(
        target_department_id=target_dept.id,
        blocker_department_id=bdept.id,
        created_by_id=actor.id,
        **data,
    )
    db.add(blocker)
    db.flush()
    log_action(
        db,
        "blocker_create",
        actor,
        department_id=target_dept.id,
        details={
            "blocker_id": blocker.id,
            "blocker_dept": bdept.name,
            "task_key": blocker.task_key,
            "approval_time": blocker.approval_time,
            "slack_enabled": blocker.slack_enabled,
        },
    )
    db.commit()
    return blocker


def update_blocker(db: Session, target_dept: Department, actor: User, blocker_id: int, form: dict) -> ReportBlocker:
    blocker = db.get(ReportBlocker, blocker_id)
    if blocker is None or blocker.target_department_id != target_dept.id:
        raise ValueError("Блокер не найден.")
    data = _validate_blocker_fields(db, target_dept, form, exclude_id=blocker.id)
    bdept = data.pop("blocker_department")
    blocker.blocker_department_id = bdept.id
    blocker.task_key = data["task_key"]
    blocker.approval_text = data["approval_text"]
    blocker.approval_time = data["approval_time"]
    blocker.enabled = data["enabled"]
    blocker.slack_enabled = data["slack_enabled"]
    blocker.slack_remind_minutes = data["slack_remind_minutes"]
    blocker.slack_target = data["slack_target"]
    log_action(
        db,
        "blocker_update",
        actor,
        department_id=target_dept.id,
        details={
            "blocker_id": blocker.id,
            "blocker_dept": bdept.name,
            "task_key": blocker.task_key,
            "approval_time": blocker.approval_time,
            "enabled": blocker.enabled,
            "slack_enabled": blocker.slack_enabled,
        },
    )
    db.commit()
    return blocker


def delete_blocker(db: Session, target_dept: Department, actor: User, blocker_id: int) -> None:
    blocker = db.get(ReportBlocker, blocker_id)
    if blocker is None or blocker.target_department_id != target_dept.id:
        raise ValueError("Блокер не найден.")
    bdept = db.get(Department, blocker.blocker_department_id)
    log_action(
        db,
        "blocker_delete",
        actor,
        department_id=target_dept.id,
        details={
            "blocker_id": blocker.id,
            "blocker_dept": bdept.name if bdept else str(blocker.blocker_department_id),
            "task_key": blocker.task_key,
        },
    )
    db.delete(blocker)
    db.commit()


# ── approvals ─────────────────────────────────────────────────────────────────
def set_blocker_approval(
    db: Session,
    blocker_dept: Department,
    actor: User,
    blocker_id: int,
    task_date_str: str,
    approved: bool,
) -> None:
    blocker = db.get(ReportBlocker, blocker_id)
    if blocker is None or blocker.blocker_department_id != blocker_dept.id or not blocker.enabled:
        raise ValueError("Блокер не найден или отключён.")
    try:
        target_day = parse_date((task_date_str or "").strip())
    except ValueError as e:
        raise ValueError(f"Некорректная дата: {e}") from None

    target_dept = db.get(Department, blocker.target_department_id)
    if target_dept is None or not target_dept.active:
        raise ValueError("Целевой отдел не найден или в архиве.")

    rec = find_month(db, target_dept.id, month_of(target_day))
    if rec is None:
        raise ValueError("Месяц целевого отдела не открыт.")
    if rec.closure_json:
        raise ValueError("Месяц целевого отдела уже закрыт.")

    rules = rules_of(rec)
    task = _find_task_for_date(rec, rules, blocker.task_key, target_day)
    if task is None:
        raise ValueError("На эту дату у целевого отдела нет указанной задачи.")
    if any(s.task_id == task.id for s in rec.submissions):
        raise ValueError("Отчёт за этот день уже сдан — изменить подтверждение нельзя.")

    date_iso = target_day.isoformat()
    existing = db.scalar(
        select(ReportBlockerApproval).where(
            ReportBlockerApproval.blocker_id == blocker.id,
            ReportBlockerApproval.task_date == date_iso,
        )
    )
    if approved:
        if existing is None:
            db.add(
                ReportBlockerApproval(
                    blocker_id=blocker.id,
                    task_date=date_iso,
                    approved_by_id=actor.id,
                    approved_by_name=actor.display_name,
                    approved_at=now_iso(),
                )
            )
            log_action(
                db,
                "blocker_approve",
                actor,
                department_id=target_dept.id,
                month=rec.month,
                details={
                    "blocker_id": blocker.id,
                    "blocker_dept": blocker_dept.name,
                    "task_key": blocker.task_key,
                    "task_date": date_iso,
                    "title": task.title,
                },
            )
            db.commit()
    else:
        if existing is not None:
            db.delete(existing)
            log_action(
                db,
                "blocker_unapprove",
                actor,
                department_id=target_dept.id,
                month=rec.month,
                details={
                    "blocker_id": blocker.id,
                    "blocker_dept": blocker_dept.name,
                    "task_key": blocker.task_key,
                    "task_date": date_iso,
                    "title": task.title,
                },
            )
            db.commit()


# ── Slack reminders ───────────────────────────────────────────────────────────
def slack_configured() -> bool:
    return bool(settings.SLACK_BOT_TOKEN)


def _get_slack_client():
    from app.services.slack_requests import _default_web_client
    return _default_web_client()


def _send_to_slack_id(client: Any, slack_id: str, text: str) -> bool:
    channel_id = slack_id
    if slack_id.startswith("U"):
        opened = client.conversations_open(users=[slack_id])
        ch = (opened or {}).get("channel") or {}
        channel_id = ch.get("id") or slack_id
    client.chat_postMessage(channel=channel_id, text=text)
    return True


def _resolve_reminder_targets(db: Session, client: Any, blocker: ReportBlocker, blocker_dept: Department) -> list[str]:
    if blocker.slack_target:
        return [p.strip() for p in blocker.slack_target.split(",") if p.strip()]
    employees = list(
        db.scalars(
            select(User).where(
                User.department_id == blocker_dept.id,
                User.role == "employee",
                User.status == "active",
            )
        )
    )
    resolved: list[str] = []
    for emp in employees:
        try:
            resp = client.users_lookupByEmail(email=emp.email)
            uid = ((resp or {}).get("user") or {}).get("id")
            if uid:
                resolved.append(str(uid))
        except Exception as exc:
            log.warning("slack users_lookupByEmail failed for %s (%s): %s", emp.email, blocker_dept.slug, exc)
    return list(dict.fromkeys(resolved))


def _format_reminder_text(
    blocker: ReportBlocker,
    target_dept: Department,
    blocker_dept: Department,
    task_title: str,
    task_date: date,
) -> str:
    url = f"{settings.BASE_URL}/w/{blocker_dept.slug}"
    return (
        f"Напоминание KPI: скоро дедлайн подтверждения ({blocker.approval_time} МСК).\n"
        f"Отдел: *{target_dept.name}* — «{task_title}» за {task_date.strftime('%d.%m.%Y')}\n"
        f"Нужно подтверждение от отдела *{blocker_dept.name}*:\n"
        f"> {blocker.approval_text}\n"
        f"Открыть и подтвердить: {url}"
    )


def send_due_blocker_reminders(
    db: Session | None = None,
    *,
    client: Any = None,
    now: datetime | None = None,
) -> int:
    """Send due Slack reminders for unapproved blockers. Returns number of blocker rules reminded."""
    api = client if client is not None else (_get_slack_client() if slack_configured() else None)
    if api is None:
        return 0
    now = now or utcnow()

    def run(session: Session) -> int:
        rows = session.execute(
            select(ReportBlocker, Department)
            .join(Department, ReportBlocker.target_department_id == Department.id)
            .where(
                ReportBlocker.enabled.is_(True),
                ReportBlocker.slack_enabled.is_(True),
                Department.active.is_(True),
            )
        ).all()
        if not rows:
            return 0

        sent_count = 0
        for blocker, target_dept in rows:
            blocker_dept = session.get(Department, blocker.blocker_department_id)
            if blocker_dept is None or not blocker_dept.active:
                continue
            tpl_rules = department_rules(target_dept)
            today = local_date(now, tpl_rules.timezone)
            rec = find_month(session, target_dept.id, month_of(today))
            if rec is None or rec.closure_json:
                continue
            rules = rules_of(rec)
            today = local_date(now, rules.timezone)
            today_iso = today.isoformat()

            task = _find_task_for_date(rec, rules, blocker.task_key, today)
            if task is None:
                continue
            if any(s.task_id == task.id for s in rec.submissions):
                continue

            deadline = blocker_deadline_for(blocker, today, rules.timezone)
            remind_at = deadline - timedelta(minutes=blocker.slack_remind_minutes)
            if not (remind_at <= now < deadline):
                continue

            already_approved = session.scalar(
                select(ReportBlockerApproval.id).where(
                    ReportBlockerApproval.blocker_id == blocker.id,
                    ReportBlockerApproval.task_date == today_iso,
                )
            )
            if already_approved:
                continue

            already_reminded = session.scalar(
                select(ReportBlockerReminder.id).where(
                    ReportBlockerReminder.blocker_id == blocker.id,
                    ReportBlockerReminder.task_date == today_iso,
                )
            )
            if already_reminded:
                continue

            targets = _resolve_reminder_targets(session, api, blocker, blocker_dept)
            if not targets:
                log.warning(
                    "blocker reminder skipped (no Slack target) blocker_id=%s dept=%s",
                    blocker.id, blocker_dept.slug,
                )
                continue

            text = _format_reminder_text(blocker, target_dept, blocker_dept, task.title, today)
            delivered: list[str] = []
            for tid in targets:
                try:
                    if _send_to_slack_id(api, tid, text):
                        delivered.append(tid)
                except Exception as exc:
                    log.warning("blocker reminder Slack send failed blocker_id=%s target=%s: %s",
                                blocker.id, tid, exc)
            if not delivered:
                continue

            session.add(
                ReportBlockerReminder(
                    blocker_id=blocker.id,
                    task_date=today_iso,
                    sent_at=now_iso(),
                    target=",".join(delivered)[:200],
                )
            )
            try:
                session.commit()
                sent_count += 1
                log.info(
                    "blocker reminder sent blocker_id=%s target_dept=%s blocker_dept=%s to=%s",
                    blocker.id, target_dept.slug, blocker_dept.slug, ",".join(delivered),
                )
            except IntegrityError:
                session.rollback()
        return sent_count

    if db is not None:
        return run(db)
    with SessionLocal() as session:
        return run(session)


async def _reminder_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(send_due_blocker_reminders)
        except Exception:
            log.exception("blocker reminder tick failed")
        await asyncio.sleep(REMINDER_POLL_SECONDS)


def start_blocker_reminders() -> None:
    global _task
    if not slack_configured() or _task is not None:
        return
    _task = asyncio.create_task(_reminder_loop())
    log.info("blocker reminders loop started")


async def stop_blocker_reminders() -> None:
    global _task
    if _task is None:
        return
    _task.cancel()
    try:
        await _task
    except asyncio.CancelledError:
        pass
    _task = None
