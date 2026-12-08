from datetime import timedelta
from pathlib import Path
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.engine import local_date, utcnow
from app.models import StrategicTask, User
from app.permissions import can_submit_work, can_view_workspace, ensure, get_department, month_param
from app.security import current_user
from app.services.actions import add_analysis, ensure_current_month, submit_task
from app.services.assignments import add_strategic_comment, set_strategic_status, submit_custom_task
from app.services.daily import open_custom_tasks
from app.services.departments import list_departments
from app.services.months import current_month, find_month, month_list, review_state, rules_of, safe_calc
from app.web import form_dict, form_int, remember_variant, render, run_action, task_variant

router = APIRouter()


@router.get("/w")
def workspace_index(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.role == "employee":
        if not user.department:
            return render(
                request,
                "error.html",
                title="Отдел не назначен",
                text="Администратор ещё не назначил вам отдел.",
            )
        return RedirectResponse(f"/w/{user.department.slug}", status_code=303)
    ensure(user.is_admin)
    depts = list_departments(db)
    if len(depts) == 1:
        return RedirectResponse(f"/w/{depts[0].slug}", status_code=303)
    return render(request, "pick_department.html", depts=depts)


@router.get("/w/{slug}")
def workspace(
    request: Request,
    slug: str,
    month: str | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    dept = get_department(db, slug)
    ensure(can_view_workspace(user, dept))
    month = month_param(month, current_month())
    rec = ensure_current_month(db, dept, month)
    can_submit = can_submit_work(user, dept)
    ctx = {
        "dept": dept,
        "month": month,
        "rec": rec,
        "months": month_list(db, dept.id),
        "can_submit": can_submit,
        "custom_tasks": open_custom_tasks(db, dept),
        "strategic_tasks": list(db.scalars(select(StrategicTask).where(StrategicTask.department_id == dept.id)
                                           .order_by(StrategicTask.status.desc(), StrategicTask.created_at))),
        "rv": None,
    }
    if rec is None:
        return render(request, "workspace.html", **ctx)
    rules = rules_of(rec)
    calc, error = safe_calc(db, rec)
    closed = bool(rec.closure_json)
    ctx.update(
        rules=rules,
        calc=calc,
        error=error,
        closed=closed,
        can_submit=can_submit and not closed,
        now_tasks=[],
        overdue_tasks=[],
        today_tasks=[],
        awaiting_tasks=[],
        today=None,
        upcoming=[],
        done=[],
        issues=[],
    )
    if calc:
        rv = review_state(rec)
        ctx["rv"] = rv
        today = local_date(utcnow(), rules.timezone)
        horizon = today + timedelta(days=7)
        await_ids = {s.task_id for s in rv["awaiting"]}
        ctx["now_tasks"] = [
            r
            for r in calc.task_results
            if r.task.id not in await_ids and r.submission is None
            and (r.status == "overdue" or r.task.date <= today)
        ]
        ctx["today"] = today
        ctx["overdue_tasks"] = [r for r in ctx["now_tasks"] if r.status == "overdue"]
        ctx["today_tasks"] = [r for r in ctx["now_tasks"] if r.status != "overdue"]
        ctx["upcoming"] = [
            r
            for r in calc.task_results
            if r.task.id not in await_ids and r.submission is None and r.status == "pending"
            and today < r.task.date <= horizon
        ]
        ctx["awaiting_tasks"] = [
            {"r": r, "sub": next(s for s in rv["awaiting"] if s.task_id == r.task.id)}
            for r in calc.task_results if r.task.id in await_ids
        ]
        ctx["done"] = [r for r in calc.task_results if r.submission is not None][::-1]
        pen = {p.issue_id: p for p in calc.penalty_rows}
        ctx["issues"] = [
            {"r": i, "pen": pen.get(i.id)}
            for i in sorted(rec.issues, key=lambda x: x.date, reverse=True)
            if not i.voided
        ]
    ctx["tv"], chosen = task_variant(request)
    return remember_variant(render(request, "workspace.html", **ctx), ctx["tv"], chosen)


def _month_for_submission(db: Session, user: User, slug: str, month: str):
    dept = get_department(db, slug)
    ensure(can_submit_work(user, dept))
    rec = find_month(db, dept.id, month_param(month, month))
    if rec is None:
        raise HTTPException(404, "Месяц не открыт")
    if rec.closure_json:
        raise HTTPException(400, "Месяц закрыт для изменений")
    return dept, rec


@router.post("/w/{slug}/{month}/submit")
async def submit(
    request: Request,
    slug: str,
    month: str,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    dept, rec = _month_for_submission(db, user, slug, month)
    form = await request.form()
    answers = {k[len("check_"):]: v for k, v in form.items() if isinstance(v, str) and k.startswith("check_")}

    attachment_url = str(form.get("attachment_url") or "").strip()
    attachment_name = "Google Таблица" if "docs.google.com" in attachment_url else ("Ссылка на документ" if attachment_url else None)

    upload = form.get("attachment_file")
    if hasattr(upload, "filename") and upload.filename:
        filename = Path(upload.filename).name
        if filename:
            upload_dir = Path("data/uploads/finance")
            upload_dir.mkdir(parents=True, exist_ok=True)
            saved_name = f"{uuid.uuid4().hex[:10]}_{filename}"
            target_path = upload_dir / saved_name
            contents = await upload.read()
            if contents:
                target_path.write_bytes(contents)
                attachment_url = f"/uploads/finance/{saved_name}"
                attachment_name = filename

    task_id = str(form.get("task_id", "") or "")
    comment = str(form.get("comment", "") or "")
    rev_str = str(form.get("revision", "") or "")
    rev = int(rev_str) if rev_str.isdigit() else None

    run_action(
        request,
        db,
        lambda: submit_task(
            db,
            rec,
            user,
            task_id,
            answers if answers else None,
            comment,
            rev,
            attachment_url=attachment_url or None,
            attachment_name=attachment_name or None,
        ),
        "Задача сдана и ждёт проверки фаундера.",
    )
    return RedirectResponse(f"/w/{slug}?month={rec.month}", status_code=303)


@router.post("/w/{slug}/{month}/analysis")
def analysis(
    request: Request,
    slug: str,
    month: str,
    form: dict = Depends(form_dict),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    dept, rec = _month_for_submission(db, user, slug, month)
    run_action(
        request,
        db,
        lambda: add_analysis(
            db,
            rec,
            user,
            form.get("issue_id", ""),
            form.get("analysis", ""),
            form_int(form),
        ),
        "Разбор сохранён.",
    )
    return RedirectResponse(f"/w/{slug}?month={rec.month}#issues", status_code=303)


@router.post("/w/{slug}/custom/{task_id}/submit")
def custom_submit(request: Request, slug: str, task_id: str, form: dict = Depends(form_dict),
                  user: User = Depends(current_user), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    ensure(can_submit_work(user, dept))
    run_action(request, db, lambda: submit_custom_task(db, dept, user, task_id, form.get("comment", "")),
               "Задача сдана и ждёт проверки фаундера.")
    return RedirectResponse(f"/w/{slug}#custom", status_code=303)


@router.post("/w/{slug}/strategic/{task_id}/status")
def strategic_status(request: Request, slug: str, task_id: str, form: dict = Depends(form_dict),
                     user: User = Depends(current_user), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    ensure(can_submit_work(user, dept))
    run_action(request, db, lambda: set_strategic_status(db, dept, user, task_id, form.get("status", "")),
               "Статус обновлён.")
    return RedirectResponse(f"/w/{slug}#strategic", status_code=303)


@router.post("/w/{slug}/strategic/{task_id}/comment")
def strategic_comment(request: Request, slug: str, task_id: str, form: dict = Depends(form_dict),
                      user: User = Depends(current_user), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    ensure(can_submit_work(user, dept))
    run_action(request, db, lambda: add_strategic_comment(db, dept, user, task_id, form.get("body", "")),
               "Комментарий добавлен.")
    return RedirectResponse(f"/w/{slug}#strategic", status_code=303)
