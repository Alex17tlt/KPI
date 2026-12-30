"""Founder/admin UI to configure daily-report blocker rules for a department."""
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Department, ReportBlocker, User
from app.permissions import get_department
from app.security import require_founder
from app.services.blockers import (create_blocker, delete_blocker, slack_configured,
                                   today_blocker_statuses, update_blocker)
from app.services.departments import department_rules, list_departments
from app.web import form_dict, render, run_action

router = APIRouter()


def _task_options(dept: Department) -> list[dict[str, str]]:
    rules = department_rules(dept)
    out = []
    for t in rules.tasks:
        try:
            hhmm = rules.resolve_time(t.time)
        except ValueError:
            hhmm = t.time
        out.append({"key": t.key, "title": t.title, "time": hhmm})
    return out


@router.get("/d/{slug}/blockers")
def blockers_page(
    request: Request,
    slug: str,
    user: User = Depends(require_founder),
    db: Session = Depends(get_db),
):
    dept = get_department(db, slug)
    other_depts = [d for d in list_departments(db, only_active=True) if d.id != dept.id]
    blockers = list(
        db.scalars(
            select(ReportBlocker)
            .where(ReportBlocker.target_department_id == dept.id)
            .order_by(ReportBlocker.task_key, ReportBlocker.approval_time, ReportBlocker.id)
        )
    )
    statuses = today_blocker_statuses(db, dept)
    status_by_id = {s.blocker.id: s for s in statuses}
    return render(
        request,
        "blockers.html",
        dept=dept,
        blockers=blockers,
        statuses=statuses,
        status_by_id=status_by_id,
        other_depts=other_depts,
        task_options=_task_options(dept),
        slack_on=slack_configured(),
    )


@router.post("/d/{slug}/blockers")
def blocker_add(
    request: Request,
    slug: str,
    form: dict = Depends(form_dict),
    user: User = Depends(require_founder),
    db: Session = Depends(get_db),
):
    dept = get_department(db, slug)
    run_action(request, db, lambda: create_blocker(db, dept, user, form), "Блокер добавлен.")
    return RedirectResponse(f"/d/{slug}/blockers", status_code=303)


@router.post("/d/{slug}/blockers/{blocker_id}")
def blocker_edit(
    request: Request,
    slug: str,
    blocker_id: int,
    form: dict = Depends(form_dict),
    user: User = Depends(require_founder),
    db: Session = Depends(get_db),
):
    dept = get_department(db, slug)
    run_action(request, db, lambda: update_blocker(db, dept, user, blocker_id, form), "Блокер сохранён.")
    return RedirectResponse(f"/d/{slug}/blockers", status_code=303)


@router.post("/d/{slug}/blockers/{blocker_id}/delete")
def blocker_delete(
    request: Request,
    slug: str,
    blocker_id: int,
    user: User = Depends(require_founder),
    db: Session = Depends(get_db),
):
    dept = get_department(db, slug)
    run_action(request, db, lambda: delete_blocker(db, dept, user, blocker_id), "Блокер удалён.")
    return RedirectResponse(f"/d/{slug}/blockers", status_code=303)
