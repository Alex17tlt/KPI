""""Сегодня" view-models: what a department owes today and what awaits founder review."""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.engine import iso, local_date, parse_date, utcnow
from app.models import CustomTask, Department, MonthRecord
from app.services.months import review_state

CUSTOM_STATUS = {
    "todo": "pending",
    "submitted": "awaiting",
    "accepted": "done",
    "declined": "pending",
}


def _custom_item(t: CustomTask) -> dict:
    return {"kind": "custom", "id": t.id, "title": t.title, "time": t.due_time, "block": None,
            "detail": t.detail or "", "status": CUSTOM_STATUS.get(t.status, "pending"),
            "sub": t, "emp_comment": t.employee_comment, "returned": t.status == "declined",
            "review_comment": t.review_comment or ""}


def today_view(db: Session, dept: Department, rec: MonthRecord | None, calc, rules, today: date | None = None):
    """Founder-facing list: today's tasks, unfinished work from earlier days, and items awaiting review."""
    if rec is None or calc is None:
        return None
    today = today or local_date(utcnow(), rules.timezone)
    rv = review_state(rec)
    await_ids = {s.task_id for s in rv["awaiting"]}
    sub_by_id = {s.task_id: s for s in rv["awaiting"]}
    declined = rv["declined"]

    entries: list[dict] = []
    awaiting: list[dict] = []
    overdue: list[dict] = []
    upcoming: list[dict] = []
    horizon = today + timedelta(days=7)
    for r in calc.task_results:
        if r.task.id in await_ids:
            when = "today" if r.task.date == today else "awaiting"
            status = "awaiting"
        elif r.task.date == today:
            when, status = "today", r.status
        elif r.task.date < today and r.status not in ("done", "violation"):
            when, status = "overdue", "overdue"
        elif today < r.task.date <= horizon and r.status not in ("done", "violation"):
            when, status = "upcoming", "pending"
        else:
            continue
        sub = sub_by_id.get(r.task.id)
        accepted = r.submission
        violation = None
        if status == "violation" and accepted is not None:
            violation = {
                "late": accepted.at > r.task.deadline,
                "submitted_at": iso(accepted.at),
                "deadline": iso(r.task.deadline),
                "by": accepted.by or "",
                "comment": accepted.comment or "",
                "answers": [{"label": c.label, "yes": accepted.checks.get(c.key) is True}
                            for c in r.task.checks],
            }
        still_open = when == "overdue" or (when == "today" and status in ("overdue", "pending"))
        decline = declined.get(r.task.id) if still_open else None
        item = {"kind": "task", "id": r.task.id, "title": r.task.title, "time": r.task.time,
                "due": r.task.date, "block": r.task.block, "detail": r.task.detail or "", "status": status,
                "checks": list(r.task.checks), "sub": sub, "violation": violation,
                "emp_comment": (sub.comment or "") if sub else "",
                "returned": decline is not None, "review_comment": (decline.comment or "") if decline else ""}
        {"today": entries, "awaiting": awaiting, "overdue": overdue, "upcoming": upcoming}[when].append(item)

    customs = list(db.scalars(select(CustomTask).where(CustomTask.department_id == dept.id)
                              .order_by(CustomTask.due_date, CustomTask.due_time)))
    for t in customs:
        item = _custom_item(t)
        item["due"] = parse_date(t.due_date)
        if t.due_date == today.isoformat():
            entries.append(item)
        elif t.status == "submitted":
            awaiting.append(item)
        elif item["due"] < today and t.status in ("todo", "declined"):
            item["status"] = "overdue"
            overdue.append(item)
        elif today < item["due"] <= horizon and t.status in ("todo", "declined"):
            item["status"] = "pending"
            upcoming.append(item)

    def sort_key(i: dict):
        return (i["time"], i["title"])

    entries.sort(key=sort_key)
    awaiting.sort(key=sort_key)
    overdue.sort(key=lambda i: (i["due"], i["time"], i["title"]))
    upcoming.sort(key=lambda i: (i["due"], i["time"], i["title"]))
    # Disjoint lanes: a task lives in exactly one of today_work / to_check / overdue.
    today_work = [i for i in entries if i["status"] != "awaiting"]
    to_check = [i for i in entries if i["status"] == "awaiting"] + awaiting
    to_check.sort(key=lambda i: (i["due"], i["time"], i["title"]))
    n_awaiting_total = len(to_check)
    return {"date": today, "entries": entries, "awaiting": awaiting, "overdue": overdue,
            "today_work": today_work, "to_check": to_check, "upcoming": upcoming,
            "n_items": len(entries), "n_awaiting": len(awaiting), "n_overdue": len(overdue),
            "n_awaiting_total": n_awaiting_total}


def open_custom_tasks(db: Session, dept: Department) -> list[CustomTask]:
    """Custom tasks relevant for the employee workspace: not yet accepted."""
    return list(db.scalars(select(CustomTask).where(CustomTask.department_id == dept.id,
                                                    CustomTask.status != "accepted")
                           .order_by(CustomTask.due_date, CustomTask.due_time)))