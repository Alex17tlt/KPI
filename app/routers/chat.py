from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.llm.chat import SUGGESTIONS_EMPLOYEE, SUGGESTIONS_FOUNDER, answer
from app.models import ChatMessage, User, new_id
from app.permissions import can_chat, ensure, get_department
from app.security import current_user, limiter
from app.services.departments import list_departments
from app.web import _md, flash, render, viewing_as_employee

router = APIRouter()
MAX_QUESTION_CHARS = 2000
RATE_LIMIT_EMPLOYEE = 10
RATE_LIMIT_FOUNDER = 20
RATE_LIMIT_WINDOW_SEC = 3600  # 1 hour


def _rate_limit(user: User) -> int:
    return RATE_LIMIT_FOUNDER if user.is_founder else RATE_LIMIT_EMPLOYEE


def _wants_json(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "application/json" in accept or request.headers.get("x-requested-with") == "XMLHttpRequest"


def _thread(request: Request) -> str:
    if not request.session.get("chat_thread"):
        request.session["chat_thread"] = new_id()
    return request.session["chat_thread"]


def list_user_threads(db: Session, user_id: int) -> list[dict]:
    rows = list(
        db.scalars(
            select(ChatMessage)
            .where(ChatMessage.user_id == user_id)
            .order_by(ChatMessage.id.desc())
        )
    )
    threads_map: dict[str, dict] = {}
    for m in rows:
        t = m.thread
        if t not in threads_map:
            threads_map[t] = {
                "thread": t,
                "created_at": m.created_at,
                "updated_at": m.created_at,
                "first_question": m.content if m.role == "user" else "",
                "last_content": m.content,
                "count": 1,
            }
        else:
            threads_map[t]["count"] += 1
            threads_map[t]["created_at"] = m.created_at
            if m.role == "user":
                threads_map[t]["first_question"] = m.content

    out = []
    for t_data in threads_map.values():
        q = t_data["first_question"] or t_data["last_content"] or "Новый диалог"
        title = q.strip().replace("\n", " ")
        if len(title) > 42:
            title = title[:40] + "…"
        t_data["title"] = title
        out.append(t_data)
    return out


@router.get("/chat")
def chat_page(
    request: Request,
    dept: str = "",
    thread: str = "",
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

    threads = list_user_threads(db, user.id)

    # Determine active thread
    req_thread = thread.strip()
    if req_thread:
        active_thread = req_thread
        request.session["chat_thread"] = active_thread
    else:
        active_thread = request.session.get("chat_thread")
        if not active_thread:
            if threads:
                active_thread = threads[0]["thread"]
            else:
                active_thread = new_id()
            request.session["chat_thread"] = active_thread

    msgs = list(
        db.scalars(
            select(ChatMessage)
            .where(
                ChatMessage.user_id == user.id,
                ChatMessage.thread == active_thread,
            )
            .order_by(ChatMessage.id)
        )
    )
    return render(
        request,
        "chat.html",
        msgs=msgs,
        threads=threads,
        active_thread=active_thread,
        depts=depts,
        dept=dept,
        suggestions=suggestions,
        max_chars=MAX_QUESTION_CHARS,
        rate_limit_per_hour=_rate_limit(user),
        is_employee=as_employee,
        llm_ready=bool(settings.OPENROUTER_API_KEY),
    )


@router.post("/chat")
def chat_post(
    request: Request,
    question: str = Form(...),
    dept: str = Form(""),
    thread: str = Form(""),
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
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Отдел не назначен."}, status_code=400)
            flash(request, "Отдел не назначен.", "error")
            return RedirectResponse("/chat", status_code=303)
        dept = target_dept.slug
    else:
        target_dept = get_department(db, dept) if dept else None

    raw_q = question.strip()
    if len(raw_q) > MAX_QUESTION_CHARS:
        err = f"Вопрос слишком длинный. Максимум {MAX_QUESTION_CHARS} символов."
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": err}, status_code=400)
        flash(request, err, "error")
        return RedirectResponse(f"/chat?dept={dept}#end", status_code=303)

    q = raw_q[:MAX_QUESTION_CHARS]
    if not q:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": "Вопрос не может быть пустым."}, status_code=400)
        return RedirectResponse(f"/chat?dept={dept}#end", status_code=303)

    active_thread = thread.strip() or _thread(request)
    request.session["chat_thread"] = active_thread

    key = f"chat:{user.id}"
    limit = _rate_limit(user)
    if limiter.blocked(key, limit=limit, window=RATE_LIMIT_WINDOW_SEC):
        err = f"Лимит запросов исчерпан ({limit} запросов в час). Попробуйте позже."
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": err}, status_code=429)
        flash(request, err, "error")
    else:
        limiter.hit(key)
        msg = answer(db, user, active_thread, q, target_dept, as_employee=as_employee)
        if _wants_json(request):
            is_err = bool((msg.meta or {}).get("error"))
            return JSONResponse({
                "ok": not is_err,
                "content": msg.content,
                "html": str(_md(msg.content)),
                "error": is_err,
                "thread": active_thread,
            })

    return RedirectResponse(f"/chat?dept={dept}&thread={active_thread}#end", status_code=303)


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
    new_thread = new_id()
    request.session["chat_thread"] = new_thread
    return RedirectResponse(f"/chat?dept={dept}&thread={new_thread}", status_code=303)


@router.post("/chat/delete")
def chat_delete(
    request: Request,
    thread: str = Form(...),
    dept: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    ensure(can_chat(user))
    target_thread = thread.strip()
    if target_thread:
        msgs_to_del = list(
            db.scalars(
                select(ChatMessage)
                .where(
                    ChatMessage.user_id == user.id,
                    ChatMessage.thread == target_thread,
                )
            )
        )
        for m in msgs_to_del:
            db.delete(m)
        db.commit()

    if request.session.get("chat_thread") == target_thread:
        request.session["chat_thread"] = new_id()

    if _wants_json(request):
        return JSONResponse({"ok": True, "deleted": target_thread})

    return RedirectResponse(f"/chat?dept={dept}", status_code=303)
