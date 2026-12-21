from types import SimpleNamespace

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.engine import local_date, utcnow
from app.models import CustomTask, MonthRecord, User
from app.permissions import can_view_overview, ensure
from app.security import current_user
from app.services.actions import ensure_current_month
<<<<<<< HEAD
from app.services.assignments import list_work_items, work_board
=======
from app.services.assignments import list_work_items, logs_own_work
>>>>>>> c065c61dfd2318c5ca4ad143c633c388d578aea6
from app.services.daily import today_view
from app.services.departments import list_departments
from app.services.months import current_month, rules_of, safe_calc
from app.services.visuals import attention, block_views, is_final, metric_cards, money_split, score
from app.web import remember_admin_view, render

router = APIRouter()
TREND_MONTHS = 6


@router.get("/dashboard")
def dashboard(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ensure(can_view_overview(user))
    remember_admin_view(request, user, "founder")
    month = current_month()
    rows = []
    now = utcnow()
    today_iso = local_date(now, "Europe/Moscow").isoformat()
    for dept in list_departments(db):
        if user.is_founder:
            ensure_current_month(db, dept, month)
        recs = list(db.scalars(select(MonthRecord).where(MonthRecord.department_id == dept.id)
                               .order_by(MonthRecord.month.desc()).limit(TREND_MONTHS)))[::-1]
        trend = []
        for r in recs:
            calc, error = safe_calc(db, r)
            item = {"month": r.month, "rec": r, "calc": calc, "error": error}
            if calc:
                item.update(rules=rules_of(r), final=is_final(calc), score=score(calc))
            trend.append(item)
        current = trend[-1] if trend else None
        if current and current.get("calc"):
            current["blocks"] = block_views(current["rules"], current["calc"])
            current["money"] = money_split(current["calc"])
            current["metric_cards"] = metric_cards(current["rules"], current["calc"])
            current["today"] = today_view(db, dept, current["rec"], current["calc"],
                                          current["rules"], now=now)
        unclosed = [r.month for r in recs if r.month < month and not r.closure_json]
<<<<<<< HEAD
        att = attention(current.get("calc") if current else None, current.get("rules") if current else None, unclosed)
        board = work_board(list_work_items(db, dept))
        fresh = [SimpleNamespace(title=t.title, deadline=t.deadline) for t in board["todo"]]
        fresh += [SimpleNamespace(title=t.title, deadline=t.due_date) for t in db.scalars(
            select(CustomTask).where(CustomTask.department_id == dept.id, CustomTask.status.in_(("todo", "declined")))
            .order_by(CustomTask.due_date, CustomTask.due_time))]
        active = [SimpleNamespace(title=t.title, deadline=t.deadline) for t in board["in_progress"]]
        active += [SimpleNamespace(title=t.title, deadline=t.due_date) for t in db.scalars(
            select(CustomTask).where(CustomTask.department_id == dept.id, CustomTask.status.in_(("in_progress", "submitted")))
            .order_by(CustomTask.due_date, CustomTask.due_time))]
        work = {"new": fresh, "active": active,
                "counts": {k: len(v) for k, v in board.items()}}
=======
        att = attention(current.get("calc") if current else None, current.get("rules") if current else None,
                        unclosed, include_overdue=False)
        def task_row(title, deadline, detail):
            return SimpleNamespace(title=title, deadline=deadline or None, detail=(detail or "").strip())

        work = None
        if logs_own_work(dept):
            overdue, active = [], []

            def place(title, deadline, detail, *, working):
                row = task_row(title, deadline, detail)
                if deadline and deadline < today_iso:
                    overdue.append(row)
                elif working:
                    active.append(row)

            for t in list_work_items(db, dept):
                if t.status != "done":
                    place(t.title, t.deadline, t.detail, working=t.status == "in_progress")
            for t in db.scalars(select(CustomTask).where(
                    CustomTask.department_id == dept.id,
                    CustomTask.status.in_(("todo", "declined", "in_progress", "submitted")))
                    .order_by(CustomTask.due_date, CustomTask.due_time)):
                place(t.title, t.due_date, t.detail, working=t.status in ("in_progress", "submitted"))
            work = {"overdue": overdue, "active": active, "anchor": "work", "show_empty": True}
        else:
            overdue, active = [], []
            for t in db.scalars(select(CustomTask).where(
                    CustomTask.department_id == dept.id, CustomTask.status == "in_progress")
                    .order_by(CustomTask.due_date, CustomTask.due_time)):
                row = task_row(t.title, t.due_date, t.detail)
                (overdue if t.due_date < today_iso else active).append(row)
            if overdue or active:
                work = {"overdue": overdue, "active": active, "anchor": "custom", "show_empty": False}
>>>>>>> c065c61dfd2318c5ca4ad143c633c388d578aea6
        rows.append({"dept": dept, "trend": trend, "current": current, "attention": att, "work": work})
    def sort_key(r):  # worst score first; departments without a score % (variable/fixed pay) go last
        c = r["current"]
        return c["score"] if c and "score" in c and c["calc"].needs_tasks else 1000

    rows.sort(key=sort_key)
    return render(request, "dashboard.html", rows=rows, month=month, today_iso=today_iso)
