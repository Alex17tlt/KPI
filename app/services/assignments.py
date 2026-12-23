"""Founder-assigned tasks: one-off custom tasks and strategic tasks (optional KPI impact)."""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import log_action
from app.engine.calendar import parse_date
from app.models import CustomTask, Department, StrategicComment, StrategicTask, User, WorkItem, new_id, now_iso
from app.services.actions import ActionError
from app.services.departments import department_rules

TIME_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")


# ── validation ────────────────────────────────────────────────────────────────
def _text(value, label: str, max_len: int, required: bool = True) -> str:
    v = (value or "").strip()
    if required and not v:
        raise ActionError(f"{label}: заполните поле.")
    if len(v) > max_len:
        raise ActionError(f"{label}: не более {max_len} символов.")
    return v


def _date(value, label: str, required: bool = False) -> str | None:
    v = (value or "").strip()
    if not v:
        if required:
            raise ActionError(f"{label}: укажите дату.")
        return None
    try:
        return parse_date(v).isoformat()
    except ValueError:
        raise ActionError(f"{label}: некорректная дата (ГГГГ-ММ-ДД).") from None


def _time(value) -> str:
    v = (value or "").strip()
    if not v:
        return "18:00"
    if not TIME_RE.match(v):
        raise ActionError("Время: нужен формат ЧЧ:ММ.")
    return v


def _amount(form: dict, key: str, label: str) -> float:
    raw = (form.get(key) or "").strip().replace(" ", "").replace(",", ".")
    if not raw:
        return 0.0
    try:
        v = float(raw)
    except ValueError:
        raise ActionError(f"{label}: нужно число.") from None
    if v < 0:
        raise ActionError(f"{label}: не может быть отрицательным.")
    return v


def _kpi_fields(form: dict) -> tuple[bool, float, float]:
    impact = form.get("kpi_impact") == "on"
    bonus = _amount(form, "bonus_amount", "Плюс к KPI")
    penalty = _amount(form, "penalty_amount", "Минус к KPI")
    if not impact:
        bonus = penalty = 0.0
    return impact, bonus, penalty


# ── custom tasks ──────────────────────────────────────────────────────────────
def _custom_task(db: Session, dept: Department, task_id: str) -> CustomTask:
    task = db.get(CustomTask, task_id)
    if task is None or task.department_id != dept.id:
        raise ActionError("Задача не найдена.")
    return task


def create_custom_task(db: Session, dept: Department, user: User, form: dict, *,
                       attachment_url: str | None = None, attachment_name: str | None = None) -> None:
    impact, bonus, penalty = _kpi_fields(form)
    task = CustomTask(
        id=new_id(), department_id=dept.id,
        title=_text(form.get("title"), "Название", 300),
        detail=_text(form.get("detail"), "Описание", 4000, required=False),
        due_date=_date(form.get("due_date") or form.get("deadline"), "Срок", required=True), due_time=_time(form.get("due_time")),
        status="todo", kpi_impact=impact, bonus_amount=bonus, penalty_amount=penalty,
        attachment_url=attachment_url, attachment_name=attachment_name,
        created_by_id=user.id, created_at=now_iso(), updated_at=now_iso())
    db.add(task)
    log_action(db, "custom_task_add", user, department_id=dept.id, details={
        "task_id": task.id, "title": task.title, "due": f"{task.due_date} {task.due_time}",
        "kpi_impact": impact, "bonus": bonus, "penalty": penalty})
    db.commit()


def update_custom_task(db: Session, dept: Department, user: User, task_id: str, form: dict) -> None:
    task = _custom_task(db, dept, task_id)
    impact, bonus, penalty = _kpi_fields(form)
    before = {"title": task.title, "due": f"{task.due_date} {task.due_time}"}
    task.title = _text(form.get("title"), "Название", 300)
    task.detail = _text(form.get("detail"), "Описание", 4000, required=False)
    task.due_date = _date(form.get("due_date"), "Срок", required=True)
    task.due_time = _time(form.get("due_time"))
    task.kpi_impact, task.bonus_amount, task.penalty_amount = impact, bonus, penalty
    task.updated_at = now_iso()
    log_action(db, "custom_task_edit", user, department_id=dept.id, details={
        "task_id": task.id, "title": task.title, "before": before,
        "kpi_impact": impact, "bonus": bonus, "penalty": penalty})
    db.commit()


def delete_custom_task(db: Session, dept: Department, user: User, task_id: str) -> None:
    task = _custom_task(db, dept, task_id)
    log_action(db, "custom_task_delete", user, department_id=dept.id, details={
        "task_id": task.id, "title": task.title})
    db.delete(task)
    db.commit()


def start_custom_task(db: Session, dept: Department, user: User, task_id: str) -> None:
    task = _custom_task(db, dept, task_id)
    if task.status not in ("todo", "declined"):
        raise ActionError("Задача уже в работе." if task.status == "in_progress"
                          else "Задача уже выполнена.")
    task.status = "in_progress"
    task.updated_at = now_iso()
    log_action(db, "custom_task_start", user, department_id=dept.id, details={
        "task_id": task.id, "title": task.title})
    db.commit()


def submit_custom_task(db: Session, dept: Department, user: User, task_id: str, comment: str) -> str:
    """Submit a founder task. It is accepted by default and lands in Сделано."""
    task = _custom_task(db, dept, task_id)
    if task.status not in ("todo", "in_progress", "declined"):
        raise ActionError("Задача уже выполнена.")
    comment = _text(comment, "Комментарий", 4000, required=False)
    now = now_iso()
    task.submitted_at = now
    task.submitted_by = user.display_name
    task.employee_comment = comment
    task.updated_at = now
    task.status = "accepted"
    task.reviewed_at = now
    task.reviewed_by = ""
    task.review_comment = ""
    log_action(db, "custom_task_autoaccept", user, department_id=dept.id, details={
        "task_id": task.id, "title": task.title, "comment": comment, "due": f"{task.due_date} {task.due_time}"})
    db.commit()
    return task.status


def review_custom_task(db: Session, dept: Department, user: User, task_id: str,
                       decision: str, comment: str) -> None:
    task = _custom_task(db, dept, task_id)
    if decision not in ("accept", "decline", "comment"):
        raise ActionError("Укажите решение: принять, отклонить или оставить комментарий.")
    done = task.status in ("submitted", "accepted")
    if decision == "accept":
        if task.status != "submitted":
            raise ActionError("Задача не сдана — принимать нечего." if not done else "Задача уже принята.")
    elif not done:
        raise ActionError("Задача ещё не сдана.")
    comment = _text(comment, "Комментарий", 2000, required=decision == "decline")
    task.review_comment = comment
    task.reviewed_at = now_iso()
    task.reviewed_by = user.display_name
    if decision == "accept":
        task.status = "accepted"
        action = "custom_task_accept"
    elif decision == "decline":
        task.status = "in_progress"
        action = "custom_task_decline"
    else:
        if task.status == "submitted":
            task.status = "accepted"
        action = "custom_task_comment"
    task.updated_at = now_iso()
    log_action(db, action, user, department_id=dept.id, details={
        "task_id": task.id, "title": task.title, "comment": comment})
    db.commit()


# ── strategic tasks ──────────────────────────────────────────────────────────
def _strategic_task(db: Session, dept: Department, task_id: str) -> StrategicTask:
    task = db.get(StrategicTask, task_id)
    if task is None or task.department_id != dept.id:
        raise ActionError("Стратегическая задача не найдена.")
    return task


def create_strategic_task(db: Session, dept: Department, user: User, form: dict) -> None:
    impact, bonus, penalty = _kpi_fields(form)
    task = StrategicTask(
        id=new_id(), department_id=dept.id,
        title=_text(form.get("title"), "Название", 300),
        detail=_text(form.get("detail"), "Описание", 4000, required=False),
        deadline=_date(form.get("deadline"), "Дедлайн"), status="todo",
        kpi_impact=impact, bonus_amount=bonus, penalty_amount=penalty,
        created_by_id=user.id, created_at=now_iso(), updated_at=now_iso())
    db.add(task)
    log_action(db, "strategic_add", user, department_id=dept.id, details={
        "task_id": task.id, "title": task.title, "deadline": task.deadline or "",
        "kpi_impact": impact, "bonus": bonus, "penalty": penalty})
    db.commit()


def update_strategic_task(db: Session, dept: Department, user: User, task_id: str, form: dict) -> None:
    task = _strategic_task(db, dept, task_id)
    impact, bonus, penalty = _kpi_fields(form)
    before = {"title": task.title, "deadline": task.deadline or ""}
    task.title = _text(form.get("title"), "Название", 300)
    task.detail = _text(form.get("detail"), "Описание", 4000, required=False)
    task.deadline = _date(form.get("deadline"), "Дедлайн")
    task.kpi_impact, task.bonus_amount, task.penalty_amount = impact, bonus, penalty
    task.updated_at = now_iso()
    log_action(db, "strategic_edit", user, department_id=dept.id, details={
        "task_id": task.id, "title": task.title, "before": before,
        "kpi_impact": impact, "bonus": bonus, "penalty": penalty})
    db.commit()


def delete_strategic_task(db: Session, dept: Department, user: User, task_id: str) -> None:
    task = _strategic_task(db, dept, task_id)
    log_action(db, "strategic_delete", user, department_id=dept.id, details={
        "task_id": task.id, "title": task.title})
    db.delete(task)
    db.commit()


def set_strategic_status(db: Session, dept: Department, user: User, task_id: str, status: str) -> None:
    task = _strategic_task(db, dept, task_id)
    if status not in ("todo", "in_progress", "done"):
        raise ActionError("Неизвестный статус.")
    before = task.status
    task.status = status
    task.updated_at = now_iso()
    log_action(db, "strategic_status", user, department_id=dept.id, details={
        "task_id": task.id, "title": task.title, "before": before, "after": status})
    db.commit()


# ── employee work log ────────────────────────────────────────────────────────
def logs_own_work(dept: Department) -> bool:
    """True when the department has no scheduled tasks (founder tasks become WorkItems)."""
    return not department_rules(dept).tasks


def has_scheduled_tasks(dept: Department) -> bool:
    return bool(department_rules(dept).tasks)


def list_work_items(db: Session, dept: Department) -> list[WorkItem]:
    rows = list(db.scalars(select(WorkItem).where(WorkItem.department_id == dept.id)))
    rows.sort(key=lambda item: item.created_at, reverse=True)
    rows.sort(key=lambda item: item.deadline or "9999-99-99")   # earliest deadline first, none last
    return rows


def work_board(items: list[WorkItem]) -> dict[str, list[WorkItem]]:
    board: dict[str, list[WorkItem]] = {"todo": [], "in_progress": [], "done": []}
    for item in items:
        board.setdefault(item.status, []).append(item)
    return board


def _work_item(db: Session, dept: Department, item_id: str) -> WorkItem:
    item = db.get(WorkItem, item_id)
    if item is None or item.department_id != dept.id:
        raise ActionError("Задача не найдена.")
    return item


def create_work_item(db: Session, dept: Department, user: User, form: dict, assign: bool = False, *,
                     attachment_url: str | None = None, attachment_name: str | None = None) -> None:
    """`assign=True` when a founder sets the task for the department's employees.
    Employees may add non-KPI work items for themselves in every department."""
    if form.get("kpi_impact") or (assign and not user.is_founder):
        raise ActionError("Поставить задачу может только фаундер.")
    item = WorkItem(
        id=new_id(), department_id=dept.id,
        title=_text(form.get("title"), "Название", 300),
        detail=_text(form.get("detail"), "Описание", 4000),
        deadline=_date(form.get("deadline"), "Дедлайн"),
        attachment_url=attachment_url, attachment_name=attachment_name,
        status="todo", assigned=assign, author_name=user.display_name, created_by_id=user.id,
        created_at=now_iso(), updated_at=now_iso())
    db.add(item)
    log_action(db, "work_item_assign" if assign else "work_item_add", user, department_id=dept.id, details={
        "task_id": item.id, "title": item.title, "detail": item.detail, "deadline": item.deadline or ""})
    db.commit()


def _ensure_employee_may_change(item: WorkItem, user: User, as_employee: bool) -> None:
    if not as_employee:
        return
    if item.assigned:
        raise ActionError("Задачу поставил фаундер — сотрудник не может её изменить или удалить.")
    if item.created_by_id != user.id:
        raise ActionError("Сотрудник может изменить только свою задачу.")


def _ensure_employee_may_progress(item: WorkItem, user: User, as_employee: bool) -> None:
    if not as_employee:
        return
    if item.assigned:
        return
    if item.created_by_id != user.id:
        raise ActionError("Сотрудник может изменить только свою задачу.")


def update_work_item(db: Session, dept: Department, user: User, item_id: str, form: dict, *,
                     as_employee: bool = False) -> None:
    item = _work_item(db, dept, item_id)
    _ensure_employee_may_change(item, user, as_employee)
    before = {"title": item.title, "detail": item.detail}
    item.title = _text(form.get("title"), "Название", 300)
    item.detail = _text(form.get("detail"), "Описание", 4000)
    item.deadline = _date(form.get("deadline"), "Дедлайн")
    item.updated_at = now_iso()
    log_action(db, "work_item_edit", user, department_id=dept.id, details={
        "task_id": item.id, "title": item.title, "detail": item.detail, "before": before})
    db.commit()


def set_work_status(db: Session, dept: Department, user: User, item_id: str, status: str, *,
                    as_employee: bool = False, comment: str = "") -> None:
    item = _work_item(db, dept, item_id)
    _ensure_employee_may_progress(item, user, as_employee)
    if status not in ("todo", "in_progress", "done"):
        raise ActionError("Неизвестный статус.")
    if item.assigned and not as_employee:
        raise ActionError("Статус задачи фаундера меняет сотрудник. После сдачи задачу можно вернуть в работу.")
    before = item.status
    now = now_iso()
    if as_employee and item.assigned:
        if status == "in_progress":
            if item.status != "todo":
                raise ActionError("Задача уже в работе." if item.status == "in_progress" else "Задача уже выполнена.")
        elif status == "done":
            if item.status not in ("todo", "in_progress"):
                raise ActionError("Задача уже выполнена.")
            item.employee_comment = _text(comment, "Комментарий", 4000, required=False)
            item.submitted_at = now
            item.submitted_by = user.display_name
            item.reviewed_at = now
            item.reviewed_by = ""
            item.review_comment = ""
        else:
            raise ActionError("Задачу фаундера нельзя вернуть в «Новые».")
    item.status = status
    item.updated_at = now
    action = "work_item_submit" if item.assigned and status == "done" else "work_item_status"
    log_action(db, action, user, department_id=dept.id, details={
        "task_id": item.id, "title": item.title, "detail": item.detail, "before": before, "after": status,
        "comment": item.employee_comment if action == "work_item_submit" else ""})
    db.commit()


def review_work_item(db: Session, dept: Department, user: User, item_id: str,
                     decision: str, comment: str) -> None:
    item = _work_item(db, dept, item_id)
    if not item.assigned:
        raise ActionError("Проверять можно только задачу, которую поставил фаундер.")
    if decision not in ("decline", "comment"):
        raise ActionError("Укажите решение: отклонить или оставить комментарий.")
    if item.status != "done":
        raise ActionError("Задача ещё не сдана.")
    comment = _text(comment, "Комментарий", 2000, required=decision == "decline")
    now = now_iso()
    item.review_comment = comment
    item.reviewed_at = now
    item.reviewed_by = user.display_name
    item.updated_at = now
    if decision == "decline":
        item.status = "in_progress"
        action = "work_item_decline"
    else:
        action = "work_item_comment"
    log_action(db, action, user, department_id=dept.id, details={
        "task_id": item.id, "title": item.title, "comment": comment})
    db.commit()


def delete_work_item(db: Session, dept: Department, user: User, item_id: str, *,
                     as_employee: bool = False) -> None:
    item = _work_item(db, dept, item_id)
    _ensure_employee_may_change(item, user, as_employee)
    log_action(db, "work_item_delete", user, department_id=dept.id, details={
        "task_id": item.id, "title": item.title})
    db.delete(item)
    db.commit()


def add_strategic_comment(db: Session, dept: Department, user: User, task_id: str, body: str) -> None:
    task = _strategic_task(db, dept, task_id)
    body = _text(body, "Комментарий", 4000)
    db.add(StrategicComment(id=new_id(), task_id=task.id, user_id=user.id,
                            author_name=user.display_name, body=body, at=now_iso()))
    log_action(db, "strategic_comment", user, department_id=dept.id, details={
        "task_id": task.id, "title": task.title})
    db.commit()