"""Open work, review requests and accepted tasks for the founder's daily view."""
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.engine import iso, local_date, parse_date, try_parse_ts, utcnow
from app.engine.calendar import at_local
from app.models import CustomTask, Department, MonthRecord
from app.services.departments import department_rules
from app.services.months import review_state


def today_view(db: Session, dept: Department, rec: MonthRecord, calc, rules, *, now: datetime | None = None):
    now = now or utcnow()
    today = local_date(now, rules.timezone)
    rv = review_state(rec)
    awaiting = {s.task_id: s for s in rv["awaiting"]}
    items = []

    def accepted_for_day(due, reviewed_at, local_today, timezone):
        reviewed = try_parse_ts(reviewed_at)
        return due == local_today or (reviewed is not None and local_date(reviewed, timezone) == local_today)

    def open_status(deadline, due, local_today):
        if now > deadline:
            return "overdue"
        if due == local_today:
            return "pending"
        return None

    for r in calc.task_results:
        task = r.task
        sub = awaiting.get(task.id)
        review = rv["accepted_rows"].get(task.id)
        if sub is not None:
            status = "awaiting"
        elif review is not None:
            if not accepted_for_day(task.date, review.at, today, rules.timezone):
                continue
            status, sub = "done", r.submission
        elif r.submission is not None or r.status in ("done", "violation"):
            continue
        else:
            status = open_status(task.deadline, task.date, today)
        if status is None:
            continue
        decline = rv["declined"].get(task.id) if status in ("pending", "overdue") else None
        items.append(dict(kind="task", id=task.id, title=task.title, time=task.time,
                          due=task.date, deadline=task.deadline, block=task.block,
                          detail=task.detail or "", status=status, checks=task.checks, sub=sub,
                          emp_comment=sub.comment if sub is not None else "", returned=decline is not None,
                          review_comment=decline.comment if decline is not None else ""))

    custom_tz = department_rules(dept).timezone
    custom_today = local_date(now, custom_tz)
    start_today = iso(at_local(custom_today, "00:00", custom_tz))
    customs = select(CustomTask).where(
        CustomTask.department_id == dept.id,
        (CustomTask.status != "accepted") | (CustomTask.due_date == custom_today.isoformat())
        | (CustomTask.reviewed_at >= start_today),
    )
    for t in db.scalars(customs):
        due = parse_date(t.due_date)
        deadline = at_local(due, t.due_time, custom_tz)
        if t.status in ("submitted", "accepted"):
            if not accepted_for_day(due, t.reviewed_at or t.submitted_at, custom_today, custom_tz):
                continue
            status = "done"
        else:
            status = open_status(deadline, due, custom_today)
        if status is None:
            continue
        returned = t.status == "declined" or (
            t.status in ("todo", "in_progress") and bool(t.reviewed_by) and bool(t.review_comment))
        items.append(dict(kind="custom", id=t.id, title=t.title, time=t.due_time, due=due,
                          deadline=deadline, detail=t.detail or "", status=status, sub=t,
                          emp_comment=t.employee_comment, returned=returned,
                          review_comment=t.review_comment))

    priority = {"awaiting": 0, "overdue": 1, "pending": 2, "done": 3}
    items.sort(key=lambda i: (priority[i["status"]], i["deadline"], i["title"], i["kind"], i["id"]))
    return {"date": today, "items": items,
            "n_awaiting_total": sum(i["status"] == "awaiting" for i in items),
            "n_overdue": sum(i["status"] == "overdue" for i in items)}


def open_custom_tasks(db: Session, dept: Department, done_days: int = 14) -> list[CustomTask]:
    """Custom tasks for the employee workspace: all open ones plus those accepted in the last `done_days` days."""
    since = iso(utcnow() - timedelta(days=done_days))
    return list(db.scalars(select(CustomTask).where(
        CustomTask.department_id == dept.id,
        (CustomTask.status != "accepted") | (CustomTask.reviewed_at >= since))
        .order_by(CustomTask.due_date, CustomTask.due_time)))


def overdue_custom_tasks(dept: Department, tasks, now: datetime | None = None) -> list[CustomTask]:
    """Custom tasks whose deadline has passed while still on the employee's side (not submitted/accepted)."""
    now = now or utcnow()
    tz = department_rules(dept).timezone
    return [t for t in tasks if t.status in ("todo", "in_progress", "declined")
            and now > at_local(parse_date(t.due_date), t.due_time, tz)]
