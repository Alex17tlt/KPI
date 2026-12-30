"""In-app notifications, fed from the audit log: every logged action may notify someone.
To notify on a new action, add a branch to on_event()."""
import logging

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.engine.schema import fmt_num
from app.models import Department, Notification, User, now_iso
from app.services.telegram import notify_users

log = logging.getLogger("kpi.notify")


def _employees(db: Session, dept_id: int) -> list[User]:
    return list(db.scalars(select(User).where(User.department_id == dept_id, User.role == "employee",
                                              User.status == "active")))


def _founders(db: Session) -> list[User]:
    return list(db.scalars(select(User).where(User.role.in_(("admin", "founder")), User.status == "active")))


def _admins(db: Session) -> list[User]:
    return list(db.scalars(select(User).where(User.role == "admin", User.status == "active")))


def push(db: Session, users, kind: str, title: str, body: str = "", link: str = "",
         department_id: int | None = None, exclude_id: int | None = None) -> None:
    recipients = []
    for u in {u.id: u for u in users}.values():
        if u.id == exclude_id:
            continue
        db.add(Notification(user_id=u.id, department_id=department_id, kind=kind, title=title[:300],
                            body=body[:4000], link=link[:300]))
        recipients.append(u)
    notify_users(recipients, title, body, link)


def unread_count(db: Session, user: User) -> int:
    return db.scalar(select(func.count()).select_from(Notification)
                     .where(Notification.user_id == user.id, Notification.read_at.is_(None))) or 0


def latest(db: Session, user: User, limit: int = 100) -> list[Notification]:
    return list(db.scalars(select(Notification).where(Notification.user_id == user.id)
                           .order_by(Notification.id.desc()).limit(limit)))


def mark_all_read(db: Session, user: User) -> None:
    db.execute(update(Notification).where(Notification.user_id == user.id, Notification.read_at.is_(None))
               .values(read_at=now_iso()))


def _join(*parts: str) -> str:
    return "\n".join(p for p in parts if p)


def _bullets(items) -> str:
    return "\n".join(f"• {x}" for x in items or [])


def on_event(db: Session, action: str, actor: User | None, department_id: int | None,
             month: str | None, reason: str, details: dict) -> None:
    try:
        _dispatch(db, action, actor, department_id, month, reason, details or {})
    except Exception:  # a notification problem must never break the action itself
        log.exception("notification dispatch failed for %s", action)


def _dispatch(db, action, actor, department_id, month, reason, d):
    if action == "signup":
        push(db, _admins(db), "signup", "Новая заявка на доступ", d.get("email", ""), "/admin/users")
        return
    if department_id is None:
        return
    dept = db.get(Department, department_id)
    if dept is None:
        return
    ex = actor.id if actor else None
    q = f"?month={month}" if month else ""
    work, over = f"/w/{dept.slug}{q}", f"/d/{dept.slug}{q}"
    why = f"Причина: {reason}" if reason else ""

    def emp(kind, title, body="", link=work):
        push(db, _employees(db, department_id), kind, title, body, link, department_id, ex)

    def fnd(kind, title, body="", link=over):
        push(db, _founders(db), kind, title, body, link, department_id, ex)

    if action == "rules_month":
        emp("rules", f"Изменены правила за {month}", _join(_bullets(d.get("changes")), why))
    elif action == "rules_template" and not d.get("silent"):
        emp("rules", "Изменены правила с нового месяца",
            _join(_bullets(d.get("changes")), "Текущий месяц не меняется.", why))
    elif action == "rules_confirm":
        emp("rules", f"Правила за {month} подтверждены", why)
    elif action == "create_month":
        emp("month", f"Открыт месяц {month}", f"Учёт с {d.get('start_date', '')}")
    elif action == "start_date":
        emp("month", f"Начало учёта за {month} изменено", f"Учёт с {d.get('after', '')} (было {d.get('before', '')})")
    elif action == "issue_add":
        text = (d.get("description") or "").strip().replace("\n", " ")
        title = f"Новое замечание: {text[:80]}" if text else "Новое замечание"
        emp("issue", title,
            _join(d.get("description", ""), "Добавьте разбор: причина и меры, чтобы не повторилось."), work + "#issues")
    elif action == "issue_void":
        emp("issue", "Замечание отменено", why, work + "#issues")
    elif action == "issue_repeat":
        emp("issue", "Замечание отмечено как повтор (штраф удвоен)" if d.get("repeat") else "Отметка повтора снята",
            "", work + "#issues")
    elif action == "metrics":
        emp("metrics", f"Обновлены показатели за {month}")
    elif action == "close":
        emp("month", f"Месяц {month} закрыт",
            _join(f"KPI: {fmt_num(d.get('bonus'))}, итого с фиксом: {fmt_num(d.get('total'))}", why))
    elif action == "reopen":
        emp("month", f"Месяц {month} открыт для правок", why)
    elif action == "submit":
        checks = d.get("checks") or {}
        problems = (["сдано после срока"] if d.get("late") else []) + \
                   (["есть ответ «Нет»"] if not all(checks.values()) else []) + \
                   ([f"сдано без подтверждения: {d['blocker_override_note']}"] if d.get("blocker_override") else [])
        body = _join(_bullets(problems), f"Комментарий: {d['comment']}" if d.get("comment") else "")
        fnd("submit", f"{dept.name}: сдана задача — требуется приёмка — {d.get('title', '')}",
            body or "Примите или отклоните задачу.", over + "#today")
    elif action == "review_accept":
        emp("review", f"Задача принята: {d.get('title', '')}",
            _join(f"Комментарий: {d['comment']}" if d.get("comment") else "Проверок по задаче нет."))
    elif action == "review_decline":
        emp("review", f"Задача возвращена: {d.get('title', '')}",
            _join(f"Комментарий: {d['comment']}" if d.get("comment") else "Сдайте задачу снова.",
                  "Задача снова в работе."))
    elif action == "analysis":
        fnd("analysis", f"{dept.name}: сдан разбор замечания", "", over + "#issues")
    elif action == "custom_task_add":
        emp("task", f"Новая задача от фаундера: {d.get('title', '')}",
            _join(f"Срок: {d.get('due', '')}", "Сдайте её до срока."), work + "#work")
    elif action == "custom_task_edit":
        emp("task", f"Задача изменена: {d.get('title', '')}",
            _join(f"Срок: {d.get('due', '')}" if d.get("due") else ""), work + "#work")
    elif action in ("custom_task_submit", "custom_task_autoaccept"):
        fnd("submit", f"{dept.name}: сдана задача фаундера — {d.get('title', '')}",
            _join(f"Комментарий: {d['comment']}" if d.get("comment") else "Задача принята по умолчанию.",
                  f"Срок: {d.get('due', '')}" if d.get("due") else ""), over + "#work")
    elif action == "custom_task_accept":
        emp("review", f"Задача фаундера принята: {d.get('title', '')}",
            _join(f"Комментарий: {d['comment']}" if d.get("comment") else ""), work + "#work")
    elif action == "custom_task_decline":
        emp("review", f"Задача фаундера возвращена: {d.get('title', '')}",
            _join(f"Комментарий: {d['comment']}" if d.get("comment") else "Сдайте задачу снова.",
                  "Задача снова в работе."), work + "#work")
    elif action == "custom_task_comment":
        emp("review", f"Комментарий фаундера к задаче: {d.get('title', '')}",
            _join(f"Комментарий: {d['comment']}" if d.get("comment") else ""), work + "#work")
    elif action == "custom_task_delete":
        emp("task", f"Задача фаундера удалена: {d.get('title', '')}", "", work + "#work")
    elif action == "strategic_add":
        emp("strategic", f"Новая стратегическая задача: {d.get('title', '')}",
            _join(f"Дедлайн: {d['deadline']}" if d.get("deadline") else ""), work + "#strategic")
    elif action == "strategic_edit":
        emp("strategic", f"Стратегическая задача изменена: {d.get('title', '')}",
            _join(f"Дедлайн: {d['deadline']}" if d.get("deadline") else ""), work + "#strategic")
    elif action == "strategic_delete":
        emp("strategic", f"Стратегическая задача удалена: {d.get('title', '')}", "", work + "#strategic")
    elif action == "strategic_status":
        fnd("strategic", f"Стратегическая задача: {d.get('title', '')} — {d.get('after', '')}",
            _join(f"Было: {d['before']}" if d.get("before") else ""), over + "#strategic")
    elif action == "strategic_comment":
        other = _founders(db) if actor and not actor.is_founder else _employees(db, department_id)
        push(db, other, "strategic", f"Комментарий к «{d.get('title', '')}»",
             "Новый комментарий по стратегической задаче.", work + "#strategic", department_id, ex)
    elif action == "work_item_assign":
        emp("work", f"Новая задача от фаундера: {d.get('title', '')}",
            _join(f"Дедлайн: {d['deadline']}" if d.get("deadline") else "", d.get("detail", "")), work + "#work")
    elif action == "work_item_add":
        fnd("work", f"{dept.name}: сотрудник описал задачу — {d.get('title', '')}",
            d.get("detail", ""), over + "#work")
    elif action == "work_item_status" and d.get("after") == "done":
        fnd("work", f"{dept.name}: задача сотрудника сделана — {d.get('title', '')}",
            d.get("detail", ""), over + "#work")
    elif action == "work_item_submit":
        fnd("work", f"{dept.name}: сдана задача фаундера — {d.get('title', '')}",
            _join(f"Комментарий: {d['comment']}" if d.get("comment") else "Задача принята по умолчанию.",
                  d.get("detail", "")), over + "#work")
    elif action == "work_item_decline":
        emp("review", f"Задача фаундера возвращена: {d.get('title', '')}",
            _join(f"Комментарий: {d['comment']}" if d.get("comment") else "Сдайте задачу снова.",
                  "Задача снова в работе."), work + "#work")
    elif action == "work_item_comment":
        emp("review", f"Комментарий фаундера к задаче: {d.get('title', '')}",
            _join(f"Комментарий: {d['comment']}" if d.get("comment") else ""), work + "#work")
