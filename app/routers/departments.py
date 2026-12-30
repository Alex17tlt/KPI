from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.engine import local_date, utcnow
from app.engine.calendar import last_date
from app.models import AuditLog, CustomTask, Department, MonthRecord, StrategicTask, User
from app.permissions import can_view_overview, ensure, get_department, month_from_range, month_param
from app.security import current_user, require_founder
from app.services.actions import (add_issue, build_preview, close_month, confirm_rules, ensure_current_month,
                                  open_month, refresh_spend_from_sheet, reopen_month, review_task, save_rule_edits,
                                  set_metrics, set_start_date, set_repeat, void_issue)
from app.services.assignments import (add_strategic_comment, create_custom_task, create_strategic_task,
                                      create_work_item, delete_custom_task, delete_strategic_task,
                                      delete_work_item, has_scheduled_tasks, list_work_items, logs_own_work,
                                      review_custom_task, review_work_item,
                                      set_strategic_status, set_work_status, update_custom_task,
                                      update_strategic_task, update_work_item)
from app.services.blockers import blocker_map_for_tasks
from app.services.daily import overdue_custom_tasks, today_view
from app.services.departments import department_rules
from app.services.months import current_month, find_month, month_list, review_state, rules_of, safe_calc
from app.services.rules_edit import diff_rules, format_errors, parse_edits
from app.routers.requests_share import list_active_share_links
from app.services.farm_requests_stats import build_farm_requests_view
from app.services.slack_requests import build_requests_view, month_fulfilment_card, month_picker_state
from app.services.task_calendar import task_calendar
from app.services.visuals import attention, metric_cards, overview
from app.web import flash, form_dict, form_int, read_task_form, remember_admin_view, render, run_action, run_with_attachment

router = APIRouter()


@router.get("/d/{slug}")
def department_month(request: Request, slug: str, month: str | None = None, status: str = "",
                     block: int | None = None, day: str | None = None,
                     req_period: str = "month", req_date: str | None = None,
                     req_from: str | None = None, req_to: str | None = None,
                     req_channel: str = "", req_handler: str = "",
                     dr_status: str = "", dr_cons: str = "", dr_prio: str = "", dr_tag: str = "",
                     dr_op: str = "", dr_kind: str = "", dr_acct_q: str = "",
                     user: User = Depends(current_user), db: Session = Depends(get_db)):
    ensure(can_view_overview(user))
    remember_admin_view(request, user, "founder")
    dept = get_department(db, slug)
    cur = current_month()
    month = month_from_range(month, req_from, cur)
    rec = ensure_current_month(db, dept, month) if user.is_founder else find_month(db, dept.id, month)
    months = month_list(db, dept.id)
    own_work = logs_own_work(dept)
    has_schedule = has_scheduled_tasks(dept)
    template_rules = department_rules(dept)
    ctx = {"dept": dept, "month": month, "rec": rec, "months": months, "block": block,
           "own_work": own_work, "has_schedule": has_schedule,
           "work_items": list_work_items(db, dept),
           "can_edit_work": False, "can_manage_work": user.is_founder,
           "work_base": f"/d/{dept.slug}",
           "auto_metrics": any(m.key == "spend" for m in template_rules.metrics),
           "spend_sync_error": None,
           "picker": month_picker_state(month)}
    now = utcnow()
    today = local_date(now, department_rules(dept).timezone)
    ctx["work_today"] = today.isoformat()
    ctx["default_start"] = today.isoformat() if (month == cur and not months) else f"{month}-01"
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
        ctx["share_links"] = list_active_share_links(db, dept.request_queue_key) if user.is_founder else []
        ctx["share_base_url"] = settings.BASE_URL
        ctx["created_share_url"] = request.session.pop("created_share_url", None)
        ctx["picker"] = month_picker_state(month, ctx["farm_requests_view"])
    if rec is None:
        return render(request, "dept_month.html", **ctx)

    _, ctx["spend_sync_error"] = refresh_spend_from_sheet(db, rec)
    rules = rules_of(rec)
    ctx["auto_metrics"] = any(m.key == "spend" for m in rules.metrics)
    calc, error = safe_calc(db, rec)
    ctx.update(rules=rules, calc=calc, error=error, closed=bool(rec.closure_json), issues=[],
               overview=None, attention=[], analysis_pending=False, today=None)
    if calc:
        ctx["today"] = today_view(db, dept, rec, calc, rules, now=now)
        ctx["blocker_states"] = blocker_map_for_tasks(
            db, dept.id, [r.task for r in calc.task_results], rules.timezone, now=now
        )
        ctx["blocker_overrides"] = {
            s.task_id: s.blocker_override_note for s in rec.submissions if s.blocker_override
        }
        pen = {p.issue_id: p for p in calc.penalty_rows}
        ctx["issues"] = [{"r": i, "pen": pen.get(i.id)}
                         for i in sorted(rec.issues, key=lambda x: (x.date, x.created_at), reverse=True)]
        ctx["analysis_pending"] = any(not i.voided and not i.analysis and pen.get(i.id) and not pen[i.id].exempt
                                      for i in rec.issues)
        awaiting_ids = {s.task_id for s in review_state(rec)["awaiting"]}
        ctx["task_calendar"] = task_calendar(month, ctx["today"]["date"], day, calc.task_results,
                                             awaiting_ids, block, status, months)
        ctx["overview"] = overview(rules, calc, rec.month, rec.start_date, today)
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
        earlier = db.scalars(select(MonthRecord).where(MonthRecord.department_id == dept.id, MonthRecord.month < cur))
        ctx["attention"] = attention(calc, rules, [r.month for r in earlier if not r.closure_json])
    ctx["today_max"] = min(today, last_date(month)).isoformat()
    ctx["audit"] = list(db.scalars(select(AuditLog).where(AuditLog.department_id == dept.id, AuditLog.month == month)
                                   .order_by(AuditLog.at.desc()).limit(50)))
    ctx["custom_tasks"] = list(db.scalars(select(CustomTask).where(CustomTask.department_id == dept.id)
                                          .order_by(CustomTask.due_date, CustomTask.due_time)))
    ctx["overdue_custom_ids"] = {t.id for t in overdue_custom_tasks(dept, ctx["custom_tasks"])}
    ctx["strategic_tasks"] = list(db.scalars(select(StrategicTask).where(StrategicTask.department_id == dept.id)
                                             .order_by(StrategicTask.created_at)))
    return render(request, "dept_month.html", **ctx)


@router.post("/d/{slug}/months")
def create_month(request: Request, slug: str, month: str = Form(...), start_date: str = Form(...),
                 user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    run_action(request, db, lambda: open_month(db, dept, month, start_date, user), f"Месяц {month} открыт.")
    return RedirectResponse(f"/d/{slug}?month={month}", status_code=303)


ACTIONS = {
    "review": (lambda db, rec, u, f: review_task(db, rec, u, f.get("task_id", ""), f.get("decision", ""),
                                                f.get("comment", ""), form_int(f),
                                                answers={k[len("check_"):]: v for k, v in f.items() if k.startswith("check_")}),
               "Решение по задаче сохранено.", "today"),
    "issue": (lambda db, rec, u, f: add_issue(db, rec, u, f, form_int(f)), "Замечание добавлено.", "issues"),
    "void": (lambda db, rec, u, f: void_issue(db, rec, u, f.get("issue_id", ""), f.get("reason", ""), form_int(f)),
             "Замечание отменено.", "issues"),
    "repeat": (lambda db, rec, u, f: set_repeat(db, rec, u, f.get("issue_id", ""), f.get("value") == "1", form_int(f)),
               "Отметка повтора обновлена.", "issues"),
    "metrics": (lambda db, rec, u, f: set_metrics(db, rec, u, f, form_int(f)), "Показатели сохранены.", "metrics"),
    "close": (lambda db, rec, u, f: close_month(db, rec, u, f.get("note", ""), form_int(f)), "Месяц закрыт.", "closure"),
    "reopen": (lambda db, rec, u, f: reopen_month(db, rec, u, f.get("reason", ""), form_int(f)),
               "Месяц снова открыт.", "closure"),
    "start-date": (lambda db, rec, u, f: set_start_date(db, rec, u, f.get("start_date", ""), form_int(f)),
                   "Начало учёта изменено.", "closure"),
    "confirm-rules": (lambda db, rec, u, f: confirm_rules(db, rec, u, f.get("reason", ""), form_int(f)),
                      "Правила месяца подтверждены.", "closure"),
}


@router.post("/d/{slug}/{month}/{action}")
def month_action(request: Request, slug: str, month: str, action: str, form: dict = Depends(form_dict),
                 user: User = Depends(require_founder), db: Session = Depends(get_db)):
    if action not in ACTIONS:
        raise HTTPException(404, "Неизвестное действие")
    dept = get_department(db, slug)
    month = month_param(month, month)
    rec = find_month(db, dept.id, month)
    if rec is None:
        raise HTTPException(404, "Месяц не открыт")
    fn, ok, anchor = ACTIONS[action]
    run_action(request, db, lambda: fn(db, rec, user, form), ok)
    return RedirectResponse(f"/d/{slug}?month={month}#{anchor}", status_code=303)


# ── founder-assigned tasks (custom one-off + strategic) ────────────────────────
def _redirect(slug: str, anchor: str, month: str | None = None):
    q = f"?month={month}" if month else ""
    return RedirectResponse(f"/d/{slug}{q}#{anchor}", status_code=303)


@router.post("/d/{slug}/custom-tasks")
def custom_create(request: Request, slug: str, form: dict = Depends(form_dict),
                  user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    run_action(request, db, lambda: create_custom_task(db, dept, user, form), "Задача создана.")
    return _redirect(slug, "custom")


@router.post("/d/{slug}/custom-tasks/{task_id}/edit")
def custom_edit(request: Request, slug: str, task_id: str, form: dict = Depends(form_dict),
                user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    run_action(request, db, lambda: update_custom_task(db, dept, user, task_id, form), "Задача изменена.")
    anchor = {"work": "work", "assigned": "assigned"}.get(form.get("from"), "custom")
    return _redirect(slug, anchor)


@router.post("/d/{slug}/custom-tasks/{task_id}/delete")
def custom_delete(request: Request, slug: str, task_id: str, form: dict = Depends(form_dict),
                  user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    run_action(request, db, lambda: delete_custom_task(db, dept, user, task_id), "Задача удалена.")
    anchor = {"work": "work", "assigned": "assigned"}.get(form.get("from"), "custom")
    return _redirect(slug, anchor)


@router.post("/d/{slug}/custom-tasks/{task_id}/review")
def custom_review(request: Request, slug: str, task_id: str, form: dict = Depends(form_dict),
                  user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    queue_month = form.get("queue_month")
    if queue_month:
        queue_month = month_param(queue_month, current_month())
    decision = form.get("decision", "")
    run_action(request, db, lambda: review_custom_task(db, dept, user, task_id,
                                                       decision, form.get("comment", "")),
               "Комментарий сохранён." if decision == "comment" else "Решение по задаче сохранено.")
    if form.get("from") in ("assigned", "work"):
        return _redirect(slug, form["from"], queue_month)
    return _redirect(slug, "today", queue_month) if queue_month else _redirect(slug, "custom")


@router.post("/d/{slug}/strategic")
def strategic_create(request: Request, slug: str, form: dict = Depends(form_dict),
                     user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    run_action(request, db, lambda: create_strategic_task(db, dept, user, form), "Стратегическая задача создана.")
    return _redirect(slug, "strategic")


@router.post("/d/{slug}/strategic/{task_id}/edit")
def strategic_edit(request: Request, slug: str, task_id: str, form: dict = Depends(form_dict),
                   user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    run_action(request, db, lambda: update_strategic_task(db, dept, user, task_id, form),
               "Стратегическая задача изменена.")
    return _redirect(slug, "strategic")


@router.post("/d/{slug}/strategic/{task_id}/delete")
def strategic_delete(request: Request, slug: str, task_id: str,
                     user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    run_action(request, db, lambda: delete_strategic_task(db, dept, user, task_id),
               "Стратегическая задача удалена.")
    return _redirect(slug, "strategic")


@router.post("/d/{slug}/strategic/{task_id}/status")
def strategic_status_route(request: Request, slug: str, task_id: str, form: dict = Depends(form_dict),
                           user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    run_action(request, db, lambda: set_strategic_status(db, dept, user, task_id, form.get("status", "")),
               "Статус обновлён.")
    return _redirect(slug, "strategic")


@router.post("/d/{slug}/work")
async def work_create(request: Request, slug: str, user: User = Depends(require_founder),
                      db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    fields, filename, contents = await read_task_form(request)

    def create(url, name):
        if fields.get("kpi_impact") or not logs_own_work(dept):
            create_custom_task(db, dept, user, fields, attachment_url=url, attachment_name=name)
        else:
            create_work_item(db, dept, user, fields, assign=True, attachment_url=url, attachment_name=name)

    run_with_attachment(request, db, dept.slug, filename, contents, fields.get("attachment_url", ""),
                        create, "Задача поставлена.")
    return _redirect(slug, "work")


@router.post("/d/{slug}/work/{item_id}/edit")
def work_edit(request: Request, slug: str, item_id: str, form: dict = Depends(form_dict),
              user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    run_action(request, db, lambda: update_work_item(db, dept, user, item_id, form), "Задача изменена.")
    return _redirect(slug, "work")


@router.post("/d/{slug}/work/{item_id}/status")
def work_status(request: Request, slug: str, item_id: str, form: dict = Depends(form_dict),
                user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    run_action(request, db, lambda: set_work_status(db, dept, user, item_id, form.get("status", "")),
               "Статус обновлён.")
    return _redirect(slug, "work")


@router.post("/d/{slug}/work/{item_id}/delete")
def work_delete(request: Request, slug: str, item_id: str,
                user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    run_action(request, db, lambda: delete_work_item(db, dept, user, item_id), "Задача удалена.")
    return _redirect(slug, "work")


@router.post("/d/{slug}/work/{item_id}/review")
def work_review(request: Request, slug: str, item_id: str, form: dict = Depends(form_dict),
                user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    decision = form.get("decision", "")
    run_action(request, db, lambda: review_work_item(db, dept, user, item_id, decision, form.get("comment", "")),
               "Комментарий сохранён." if decision == "comment" else "Задача возвращена в работу.")
    return _redirect(slug, "work")


@router.post("/d/{slug}/strategic/{task_id}/comment")
def strategic_comment_route(request: Request, slug: str, task_id: str, form: dict = Depends(form_dict),
                            user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    run_action(request, db, lambda: add_strategic_comment(db, dept, user, task_id, form.get("body", "")),
               "Комментарий добавлен.")
    return _redirect(slug, "strategic")


# ── weights & rules editor ────────────────────────────────────────────────────
def _rules_ctx(dept: Department, rec: MonthRecord | None, month: str, values: dict | None = None) -> dict:
    template = department_rules(dept)
    base = rules_of(rec) if rec else template
    month_editable = bool(rec) and not rec.closure_json
    values = values or {}
    return {"dept": dept, "rec": rec, "month": month, "base": base, "template": template,
            "month_editable": month_editable, "template_diff": diff_rules(base, template) if rec else [],
            "values": values, "scope": values.get("scope") or ("both" if month_editable else "template"),
            "preview": None}


@router.get("/d/{slug}/rules")
def rules_page(request: Request, slug: str, month: str | None = None,
               user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    month = month_param(month, current_month())
    return render(request, "rules_edit.html", **_rules_ctx(dept, find_month(db, dept.id, month), month))


@router.post("/d/{slug}/rules")
def rules_post(request: Request, slug: str, form: dict = Depends(form_dict),
               user: User = Depends(require_founder), db: Session = Depends(get_db)):
    dept = get_department(db, slug)
    month = month_param(form.get("month"), current_month())
    rec = find_month(db, dept.id, month)
    scope = form.get("scope") if form.get("scope") in ("both", "month", "template") else "template"
    form["scope"] = scope
    ctx = _rules_ctx(dept, rec, month, form)
    base = rules_of(rec) if rec and scope != "template" else department_rules(dept)
    try:
        edits = parse_edits(form, base)
        if form.get("do") == "preview":
            ctx["preview"] = build_preview(db, dept, rec, edits, scope)
            return render(request, "rules_edit.html", **ctx)
    except ValidationError as e:
        flash(request, "Правила не прошли проверку: " + format_errors(e), "error")
        return render(request, "rules_edit.html", status_code=400, **ctx)
    except ValueError as e:
        flash(request, str(e), "error")
        return render(request, "rules_edit.html", status_code=400, **ctx)
    ok = run_action(request, db, lambda: save_rule_edits(db, dept, rec, user, edits, scope,
                                                         form.get("reason", ""), form_int(form)),
                    "Изменения сохранены.")
    if ok:
        return RedirectResponse(f"/d/{slug}?month={month}", status_code=303)
    return render(request, "rules_edit.html", status_code=400, **_rules_ctx(dept, rec, month, form))
