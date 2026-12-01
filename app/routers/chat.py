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
from app.web import flash, render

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

    # Employees can only query their own department
    if user.role == "employee":
        if not user.department:
            return render(
                request,
                "error.html",
                title="Отдел не назначен",
                text="Администратор ещё не назначил вам отдел для работы с ассистентом.",
            )
        dept = user.department.slug
        depts = [user.department]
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
        is_employee=(user.role == "employee"),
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

    # Restrict employees strictly to their department
    if user.role == "employee":
        if not user.department:
            flash(request, "Отдел не назначен.", "error")
            return RedirectResponse("/chat", status_code=303)
        target_dept = user.department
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
            answer(db, user, _thread(request), q, target_dept)

    return RedirectResponse(f"/chat?dept={dept}#end", status_code=303)


@router.post("/chat/new")
def chat_new(
    request: Request,
    dept: str = Form(""),
    user: User = Depends(current_user),
):
    ensure(can_chat(user))
    if user.role == "employee" and user.department:
        dept = user.department.slug
    request.session["chat_thread"] = new_id()
    return RedirectResponse(f"/chat?dept={dept}", status_code=303)
