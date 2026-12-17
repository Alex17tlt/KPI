from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.llm.chat import SUGGESTIONS_EMPLOYEE, SUGGESTIONS_FOUNDER, answer
from app.models import ChatMessage, User, new_id
from app.permissions import can_chat, ensure, get_department
from app.security import current_user, limiter
from app.services.departments import list_departments
from app.web import flash, render, viewing_as_employee

router = APIRouter()
MAX_QUESTION_CHARS = 2000
RATE_LIMIT_REQUESTS = 10
RATE_LIMIT_WINDOW_SEC = 3600  # 1 hour


def _thread(request: Request) -> str:
    if not request.session.get("chat_thread"):
        request.session["chat_thread"] = new_id()
    return request.session["chat_thread"]


@router.get("/chat")
def chat_page(
    request: Request,
    dept: str = "",
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    ensure(can_chat(user))
    as_employee = viewing_as_employee(request, user)

    # Employees, and an admin previewing the employee workspace, stay inside one department.
    if as_employee:
        if user.role == "employee":
            target = user.department
        else:
            target = get_department(db, dept or request.session.get("view_dept") or "") if (
                dept or request.session.get("view_dept")) else None
        if target is None:
            if user.is_admin:
                return RedirectResponse("/w", status_code=303)
            return render(
                request,
                "error.html",
                title="Отдел не назначен",
                text="Администратор ещё не назначил вам отдел для работы с ассистентом.",
            )
        dept = target.slug
        depts = [target]
        suggestions = SUGGESTIONS_EMPLOYEE
    else:
        depts = list_departments(db)
        suggestions = SUGGESTIONS_FOUNDER

    msgs = list(
        db.scalars(
            select(ChatMessage)
            .where(
                ChatMessage.user_id == user.id,
                ChatMessage.thread == _thread(request),
            )
            .order_by(ChatMessage.id)
        )
    )
    return render(
        request,
        "chat.html",
        msgs=msgs,
        depts=depts,
        dept=dept,
        suggestions=suggestions,
        max_chars=MAX_QUESTION_CHARS,
        rate_limit_per_hour=RATE_LIMIT_REQUESTS,
        is_employee=as_employee,
        llm_ready=bool(settings.OPENROUTER_API_KEY),
    )


@router.post("/chat")
def chat_post(
    request: Request,
    question: str = Form(...),
    dept: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    ensure(can_chat(user))
    as_employee = viewing_as_employee(request, user)

    # Restrict the employee view to one department, including an admin previewing it.
    if as_employee:
        if user.role == "employee":
            target_dept = user.department
        else:
            slug = dept or request.session.get("view_dept") or ""
            target_dept = get_department(db, slug) if slug else None
        if target_dept is None:
            flash(request, "Отдел не назначен.", "error")
            return RedirectResponse("/chat", status_code=303)
        dept = target_dept.slug
    else:
        target_dept = get_department(db, dept) if dept else None

    raw_q = question.strip()
    if len(raw_q) > MAX_QUESTION_CHARS:
        flash(request, f"Вопрос слишком длинный. Максимум {MAX_QUESTION_CHARS} символов.", "error")
        return RedirectResponse(f"/chat?dept={dept}#end", status_code=303)

    q = raw_q[:MAX_QUESTION_CHARS]
    if q:
        key = f"chat:{user.id}"
        if limiter.blocked(key, limit=RATE_LIMIT_REQUESTS, window=RATE_LIMIT_WINDOW_SEC):
            flash(
                request,
                f"Лимит запросов исчерпан ({RATE_LIMIT_REQUESTS} запросов в час). Попробуйте позже.",
                "error",
            )
        else:
            limiter.hit(key)
            answer(db, user, _thread(request), q, target_dept, as_employee=as_employee)

    return RedirectResponse(f"/chat?dept={dept}#end", status_code=303)


@router.post("/chat/new")
def chat_new(
    request: Request,
    dept: str = Form(""),
    user: User = Depends(current_user),
):
    ensure(can_chat(user))
    if viewing_as_employee(request, user):
        if user.role == "employee" and user.department:
            dept = user.department.slug
        elif request.session.get("view_dept"):
            dept = request.session["view_dept"]
    request.session["chat_thread"] = new_id()
    return RedirectResponse(f"/chat?dept={dept}", status_code=303)
