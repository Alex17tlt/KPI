from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.engine.calendar import check_month
from app.models import Department, User
from app.security import Forbidden


def get_department(db: Session, slug: str) -> Department:
    dept = db.scalar(select(Department).where(Department.slug == slug, Department.active.is_(True)))
    if dept is None:
        raise HTTPException(404, "Отдел не найден")
    return dept


def can_view_overview(user: User) -> bool:
    return user.is_founder or user.role == "viewer"


def can_chat(user: User) -> bool:
    """Founders, viewers, and employees can talk to the AI assistant."""
    return user.is_founder or user.role in ("viewer", "employee")


def can_view_workspace(user: User, dept: Department) -> bool:
    """The department employee works here. An admin may open the same screen for any department."""
    return user.is_admin or (user.role == "employee" and user.department_id == dept.id)


def can_submit_work(user: User, dept: Department) -> bool:
    """The assigned employee submits their department's work. An admin can submit the same way.
    A founder who is not an admin cannot."""
    if user.is_admin:
        return True
    return user.role == "employee" and user.department_id == dept.id


def can_work(user: User, dept: Department) -> bool:
    """Backward-compatible alias for workspace view access."""
    return can_view_workspace(user, dept)


def ensure(condition: bool) -> None:
    if not condition:
        raise Forbidden()


def month_param(value: str | None, default: str) -> str:
    if not value:
        return default
    try:
        return check_month(value)
    except ValueError:
        raise HTTPException(400, "Месяц должен быть в формате ГГГГ-ММ") from None


def month_from_range(month: str | None, date_from: str | None, default: str) -> str:
    """KPI pages stay monthly: use `month`, otherwise the start date's month."""
    if month:
        return month_param(month, default)
    raw = (date_from or "").strip()
    if len(raw) >= 7:
        try:
            return check_month(raw[:7])
        except ValueError:
            return default
    return month_param(None, default)
