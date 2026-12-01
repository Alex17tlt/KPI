""""Сегодня" view-models: what a department owes today and what awaits founder review."""
from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.engine import iso, local_date, utcnow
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
    """Founder-facing list of today's department tasks + everything awaiting review."""
    if rec is None or calc is None:
        return None
    today = today or local_date(utcnow(), rules.timezone)
    rv = review_state(rec)
    await_ids = {s.task_id for s in rv["awaiting"]}
    sub_by_id = {s.task_id: s for s in rv["awaiting"]}

    entries: list[dict] = []
    awaiting: list[dict] = []
    for r in calc.task_results:
        if r.task.id in await_ids:
            status = "awaiting"
        elif r.task.date == today:
            status = r.status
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
        item = {"kind": "task", "id": r.task.id, "title": r.task.title, "time": r.task.time,
                "block": r.task.block, "detail": r.task.detail or "", "status": status,
                "checks": list(r.task.checks), "sub": sub, "violation": violation,
                "emp_comment": (sub.comment or "") if sub else "",
                "returned": False, "review_comment": ""}
        (entries if r.task.date == today else awaiting).append(item)

    customs = list(db.scalars(select(CustomTask).where(CustomTask.department_id == dept.id)
                              .order_by(CustomTask.due_date, CustomTask.due_time)))
    for t in customs:
        if t.due_date == today.isoformat():
            entries.append(_custom_item(t))
        elif t.status == "submitted":
            awaiting.append(_custom_item(t))

    def sort_key(i: dict):
        return (i["time"], i["title"])

    entries.sort(key=sort_key)
    awaiting.sort(key=sort_key)
    return {"date": today, "entries": entries, "awaiting": awaiting,
            "n_items": len(entries), "n_awaiting": len(awaiting)}


def open_custom_tasks(db: Session, dept: Department) -> list[CustomTask]:
    """Custom tasks relevant for the employee workspace: not yet accepted."""
    return list(db.scalars(select(CustomTask).where(CustomTask.department_id == dept.id,
                                                    CustomTask.status != "accepted")
                           .order_by(CustomTask.due_date, CustomTask.due_time)))