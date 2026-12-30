from datetime import timedelta
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.engine import local_date, utcnow
from app.models import StrategicTask, User
from app.permissions import can_submit_work, can_view_workspace, ensure, get_department, month_from_range, month_param
from app.security import current_user
from app.services.actions import add_analysis, ensure_current_month, refresh_spend_from_sheet, submit_task
from app.services.assignments import (add_strategic_comment, create_work_item, delete_work_item,
                                      has_scheduled_tasks, list_work_items, set_strategic_status,
                                      set_work_status, start_custom_task, submit_custom_task,
                                      update_work_item)
from app.services.attachments import AttachmentHistory, attachment_upload, is_document_url
from app.services.blockers import blocker_map_for_tasks, set_blocker_approval, workspace_blocker_requests
from app.services.daily import open_custom_tasks, overdue_custom_tasks
from app.services.departments import department_rules, list_departments
from app.services.months import current_month, find_month, month_list, review_state, rules_of, safe_calc
from app.services.farm_requests_stats import build_farm_requests_view
from app.services.slack_requests import build_requests_view, month_fulfilment_card, month_picker_state
from app.services.visuals import metric_cards
from app.web import (flash, form_dict, form_int, read_task_form, remember_admin_view, render,
                     run_action, run_with_attachment)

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
        if not user.department.active:
            return render(
                request,
                "error.html",
                title="Отдел в архиве",
                text="Ваш отдел перенесён в архив. Обратитесь к администратору.",
            )
        return RedirectResponse(f"/w/{user.department.slug}", status_code=303)
    ensure(user.is_admin)
    remember_admin_view(request, user, "employee")
    depts = list_departments(db)
    if len(depts) == 1:
        return RedirectResponse(f"/w/{depts[0].slug}", status_code=303)
    return render(request, "pick_department.html", depts=depts)


@router.get("/w/{slug}")
def workspace(
    request: Request,
    slug: str,
    month: str | None = None,
    req_period: str = "month",
    req_date: str | None = None,
    req_from: str | None = None,
    req_to: str | None = None,
    req_channel: str = "",
    req_handler: str = "",
    dr_status: str = "",
    dr_cons: str = "",
    dr_prio: str = "",
    dr_tag: str = "",
    dr_op: str = "",
    dr_kind: str = "",
    dr_acct_q: str = "",
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    dept = get_department(db, slug)
    ensure(can_view_workspace(user, dept))
    remember_admin_view(request, user, "employee", slug)
    month = month_from_range(month, req_from, current_month())
    rec = ensure_current_month(db, dept, month)
    spend_sync_error = None
    if rec is not None:
        _, spend_sync_error = refresh_spend_from_sheet(db, rec)
    can_submit = can_submit_work(user, dept)
    has_schedule = has_scheduled_tasks(dept)
    custom_tasks = open_custom_tasks(db, dept)
    overdue_custom = overdue_custom_tasks(dept, custom_tasks)
    ctx = {
        "dept": dept,
        "month": month,
        "rec": rec,
        "months": month_list(db, dept.id),
        "can_submit": can_submit,
        "custom_tasks": custom_tasks,
        "overdue_custom": overdue_custom,
        "overdue_custom_ids": {t.id for t in overdue_custom},
        "strategic_tasks": list(db.scalars(select(StrategicTask).where(StrategicTask.department_id == dept.id)
                                           .order_by(StrategicTask.status.desc(), StrategicTask.created_at))),
        "rv": None,
        "attachment_choices": {},
        "own_work": not has_schedule,
        "has_schedule": has_schedule,
        "work_items": list_work_items(db, dept),
        "can_edit_work": can_submit,
        "can_manage_work": can_submit,
        "work_base": f"/w/{dept.slug}",
        "work_today": local_date(utcnow(), department_rules(dept).timezone).isoformat(),
        "spend_sync_error": spend_sync_error,
        "picker": month_picker_state(month),
        "blocker_requests": workspace_blocker_requests(db, dept),
        "blocker_states": {},
    }
    if dept.request_queue_key:
        ctx["farm_requests_view"] = build_farm_requests_view(
            db, queue_key=dept.request_queue_key,
            period=req_period, ref_date=req_date,
            date_from=req_from, date_to=req_to,
            status=dr_status, consumable_type=dr_cons,
            priority=dr_prio, tag=dr_tag,
            operator=dr_op, request_kind=dr_kind, acct_q=dr_acct_q,
            month_hint=month,
        )
        ctx["farm_requests_title"] = f"Заявки · {dept.name}"
        ctx["picker"] = month_picker_state(month, ctx["farm_requests_view"])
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
        ctx["metric_cards"] = [c for c in metric_cards(rules, calc) if c["key"] != "fulfilment_percent"]
        ctx["default_pane"] = "tasks"
        if calc.variable_bonus:
            ctx["metric_cards"].append(month_fulfilment_card(db, month))
            ctx["requests_view"] = build_requests_view(
                db, period=req_period, ref_date=req_date,
                date_from=req_from, date_to=req_to,
                channel_id=req_channel, handler_id=req_handler, month_hint=month,
            )
            ctx["picker"] = month_picker_state(month, ctx["requests_view"])
        ctx["overdue_tasks"] = [r for r in ctx["now_tasks"] if r.status == "overdue"]
        ctx["today_tasks"] = [r for r in ctx["now_tasks"] if r.status != "overdue"]
        ctx["upcoming"] = [
            r
            for r in calc.task_results
            if r.task.id not in await_ids and r.submission is None and r.status == "pending"
            and today < r.task.date <= horizon
        ]
        if can_submit and not closed:
            cards = ctx["now_tasks"] + ctx["upcoming"]
            if cards:
                history = AttachmentHistory(db, rec, user.id, [r.task for r in calc.task_results])
                ctx["attachment_choices"] = {r.task.id: history.choice_for(r.task) for r in cards}
        ctx["awaiting_tasks"] = [
            {"r": r, "sub": next(s for s in rv["awaiting"] if s.task_id == r.task.id)}
            for r in calc.task_results if r.task.id in await_ids
        ]
        ctx["done"] = [r for r in calc.task_results if r.submission is not None][::-1]
        ctx["blocker_states"] = blocker_map_for_tasks(
            db, dept.id, [r.task for r in calc.task_results], rules.timezone
        )
        pen = {p.issue_id: p for p in calc.penalty_rows}
        ctx["issues"] = [
            {"r": i, "pen": pen.get(i.id)}
            for i in sorted(rec.issues, key=lambda x: x.date, reverse=True)
            if not i.voided
        ]
    return render(request, "workspace.html", **ctx)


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

    upload = form.get("attachment_file")
    contents = await upload.read() if getattr(upload, "filename", None) else b""
    task_id = str(form.get("task_id") or "")
    comment = str(form.get("comment") or "")
    blocker_override = str(form.get("blocker_override") or "") == "on"
    rev = form_int({"revision": str(form.get("revision") or "")})

    def save_submission():
        url = str(form.get("attachment_url") or "").strip()
        source = str(form.get("attachment_source_id") or "")
        name = path = source_id = None
        if contents:
            path, url, name = attachment_upload(dept.slug, upload.filename)
        elif url:
            if not is_document_url(url):
                raise ValueError("Введите действительную ссылку на документ (http:// или https://).")
            name = "Google Таблица" if urlsplit(url).hostname == "docs.google.com" else "Ссылка на документ"
        elif source:
            if not source.isascii() or not source.isdecimal() or len(source) > 19:
                raise ValueError("Выберите доступное вложение.")
            source_id = int(source)

        saved = False
        try:
            if path is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    saved = True
                    stream.write(contents)
            submit_task(db, rec, user, task_id, answers or None, comment, rev,
                        attachment_url=url or None, attachment_name=name,
                        attachment_source_id=source_id, blocker_override=blocker_override)
        except Exception:
            if saved:
                path.unlink(missing_ok=True)
            raise

    run_action(request, db, save_submission, "Задача сдана и ждёт проверки фаундера.")
    return RedirectResponse(f"/w/{slug}?month={rec.month}", status_code=303)


@router.post("/w/{slug}/blockers/{blocker_id}/approve")
def blocker_approve(
    request: Request,
    slug: str,
    blocker_id: int,
    form: dict = Depends(form_dict),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    dept = get_department(db, slug)
    ensure(can_submit_work(user, dept))
    approved = form.get("approved") in ("1", "on", "true", "yes")
    task_date = form.get("task_date", "")
    run_action(
        request,
        db,
        lambda: set_blocker_approval(db, dept, user, blocker_id, task_date, approved),
        "Подтверждение сохранено." if approved else "Подтверждение снято.",
    )
    return RedirectResponse(f"/w/{slug}#blocker-approvals", status_code=303)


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
               "Задача выполнена.")
    return RedirectResponse(f"/w/{slug}#work", status_code=303)


@router.post("/w/{slug}/custom/{task_id}/start")
def custom_start(request: Request, slug: str, task_id: str,
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    ensure(can_submit_work(user, dept))
    run_action(request, db, lambda: start_custom_task(db, dept, user, task_id), "Задача взята в работу.")
    return RedirectResponse(f"/w/{slug}#work", status_code=303)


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


def _work_redirect(slug: str):
    return RedirectResponse(f"/w/{slug}#work", status_code=303)


@router.post("/w/{slug}/work")
async def work_add(request: Request, slug: str, user: User = Depends(current_user),
                   db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    ensure(can_submit_work(user, dept))
    fields, filename, contents = await read_task_form(request)
    run_with_attachment(
        request, db, dept.slug, filename, contents, fields.get("attachment_url", ""),
        lambda url, name: create_work_item(db, dept, user, fields, attachment_url=url, attachment_name=name),
        "Задача добавлена.")
    return _work_redirect(slug)


@router.post("/w/{slug}/work/{item_id}/edit")
def work_edit(request: Request, slug: str, item_id: str, form: dict = Depends(form_dict),
              user: User = Depends(current_user), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    ensure(can_submit_work(user, dept))
    run_action(request, db, lambda: update_work_item(db, dept, user, item_id, form, as_employee=True), "Задача изменена.")
    return _work_redirect(slug)


@router.post("/w/{slug}/work/{item_id}/status")
def work_status(request: Request, slug: str, item_id: str, form: dict = Depends(form_dict),
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    ensure(can_submit_work(user, dept))
    status = form.get("status", "")
    run_action(request, db, lambda: set_work_status(db, dept, user, item_id, status,
                                                    as_employee=True, comment=form.get("comment", "")),
               "Задача выполнена." if status == "done" else "Статус обновлён.")
    return _work_redirect(slug)


@router.post("/w/{slug}/work/{item_id}/delete")
def work_delete(request: Request, slug: str, item_id: str,
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    ensure(can_submit_work(user, dept))
    run_action(request, db, lambda: delete_work_item(db, dept, user, item_id, as_employee=True), "Задача удалена.")
    return _work_redirect(slug)
