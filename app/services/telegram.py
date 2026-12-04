"""Outbound Telegram notifications and the /start link that binds a chat to a user.

Long-polling runs in the app process. The project stays on one worker, so a single
getUpdates loop is enough and does not need a public webhook.
"""
from __future__ import annotations

import asyncio
import html
import logging

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.models import User

log = logging.getLogger("kpi.telegram")

_username: str | None = None
_offset = 0
_task: asyncio.Task | None = None


def enabled() -> bool:
    return bool(settings.TELEGRAM_BOT_TOKEN)


def _post(method: str, payload: dict, timeout: float = 10) -> dict | None:
    if not enabled():
        return None
    url = f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/{method}"
    try:
        response = httpx.post(url, json=payload, timeout=timeout)
        data = response.json()
    except Exception:
        log.exception("telegram %s failed", method)
        return None
    if not data.get("ok"):
        log.warning("telegram %s rejected: %s", method, data.get("description"))
        return None
    return data


def bot_username() -> str:
    global _username
    if _username:
        return _username
    data = _post("getMe", {})
    name = ((data or {}).get("result") or {}).get("username") or ""
    if name:
        _username = name
    return name


def send_message(chat_id: str, text: str, *, html_mode: bool = False) -> None:
    payload = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}
    if html_mode:
        payload["parse_mode"] = "HTML"
    _post("sendMessage", payload, timeout=5)


def format_notice(title: str, body: str = "", link: str = "") -> str:
    parts = [f"<b>{html.escape(title)}</b>"]
    if body:
        parts.append(html.escape(body))
    if link:
        url = link if link.startswith("http") else f"{settings.BASE_URL}{link}"
        parts.append(f'<a href="{html.escape(url, quote=True)}">Открыть в KPI</a>')
    return "\n\n".join(parts)


def notify_users(users, title: str, body: str = "", link: str = "") -> None:
    if not enabled():
        return
    text = format_notice(title, body, link)
    for user in users:
        chat_id = getattr(user, "telegram_chat_id", None)
        if not chat_id:
            continue
        try:
            send_message(str(chat_id), text, html_mode=True)
        except Exception:
            log.exception("telegram notify failed for user %s", user.id)


def handle_update(update: dict, db: Session | None = None) -> None:
    message = update.get("message") or {}
    text = (message.get("text") or "").strip()
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None or not text.startswith("/"):
        return
    command, _, arg = text.partition(" ")
    command = command.split("@", 1)[0].lower()
    if command == "/start":
        _link(str(chat_id), arg.strip(), db)
    elif command == "/stop":
        _unlink(str(chat_id), db)


def _link(chat_id: str, code: str, db: Session | None) -> None:
    if not code:
        send_message(chat_id, "Откройте «Уведомления» в KPI и перейдите по ссылке «Подключить Telegram».")
        return

    def apply(session: Session) -> str | None:
        user = session.scalar(select(User).where(User.telegram_link_code == code, User.status == "active"))
        if user is None:
            return None
        previous = session.scalar(select(User).where(User.telegram_chat_id == chat_id, User.id != user.id))
        if previous is not None:
            previous.telegram_chat_id = None
        user.telegram_chat_id = chat_id
        user.telegram_link_code = None
        session.commit()
        return user.display_name

    name = _with_db(db, apply)
    if name is None:
        send_message(chat_id, "Код не найден или уже использован. Запросите новую ссылку в KPI.")
        return
    send_message(chat_id, f"Telegram подключён ({name}). Команда /stop отключает уведомления.")


def _unlink(chat_id: str, db: Session | None) -> None:
    def apply(session: Session) -> None:
        user = session.scalar(select(User).where(User.telegram_chat_id == chat_id))
        if user is not None:
            user.telegram_chat_id = None
            session.commit()

    _with_db(db, apply)
    send_message(chat_id, "Уведомления в Telegram отключены.")


def _with_db(db: Session | None, fn):
    if db is not None:
        return fn(db)
    with SessionLocal() as session:
        return fn(session)


def _consume(data: dict | None) -> None:
    global _offset
    if not data:
        return
    for update in data.get("result") or []:
        _offset = max(_offset, int(update["update_id"]) + 1)
        try:
            handle_update(update)
        except Exception:
            log.exception("telegram update failed")


async def _poll() -> None:
    await asyncio.to_thread(_post, "deleteWebhook", {})
    while True:
        data = await asyncio.to_thread(
            _post, "getUpdates", {"offset": _offset, "timeout": 25}, 35)
        if data is None:
            await asyncio.sleep(3)
            continue
        await asyncio.to_thread(_consume, data)


def start_polling() -> None:
    global _task
    if not enabled() or _task is not None:
        return
    _task = asyncio.create_task(_poll())
    log.info("telegram polling started")


async def stop_polling() -> None:
    global _task
    if _task is None:
        return
    _task.cancel()
    try:
        await _task
    except asyncio.CancelledError:
        pass
    _task = None
