"""Telegram bot adapter built with pyTelegramBotAPI (`telebot`).

Why `telebot` instead of `aiogram`:
- Matches the repo's synchronous SQLAlchemy 2.0 + gspread + slack_bolt architecture.
- All multi-step wizard state lives in `fin_drafts` (SQLite), so restarts never
  lose user progress and double-clicks stay idempotent.
- Familiar and easy to maintain for the project owner.

Security rules:
- All operations run ONLY in private chats (requisites are never sent to groups).
- Every handler checks allowlist & role via `fin_requests.service`.
- Payment requisites are never logged.
"""
from __future__ import annotations

import html
import logging
from typing import Any

from fin_requests.config import settings
from fin_requests.db import SessionLocal
from fin_requests.formatters import (
    format_alert_no_requisites,
    format_audit_history_tg,
    format_completion_notice_tg,
    format_completion_preview_tg,
    format_draft_preview_tg,
    format_edit_changes_html_lines,
    format_edit_preview_tg,
    format_request_card_tg,
    slack_dm_url,
    status_badge,
)
from fin_requests.models import (
    EDITABLE_STATUSES,
    ROLE_LABELS,
    STATUS_CANCELED,
    STATUS_COMPLETED,
    STATUS_IN_PROGRESS,
    STATUS_LABELS,
    STATUS_POSTPONED,
    STATUS_QUEUED,
    FinCurrency,
    FinDepartment,
    FinExpenseCategory,
    FinPaymentMethod,
    FinRequest,
    FinUrgency,
    FinUser,
)
from fin_requests.service import (
    ConflictError,
    DuplicateHashError,
    FinError,
    admin_create_category,
    admin_create_currency,
    admin_create_department,
    admin_create_method,
    admin_create_urgency,
    admin_create_user,
    admin_delete_department,
    admin_delete_user,
    admin_toggle_worker_routing,
    admin_update_category,
    admin_update_currency,
    admin_update_department,
    admin_update_method,
    admin_update_urgency,
    admin_update_user,
    cancel_request,
    can_requester_edit_request,
    clear_draft,
    complete_request,
    confirm_request,
    edit_request,
    get_active_admins,
    get_active_fin_workers,
    get_audit_history,
    get_cards_for_request,
    get_draft,
    get_request,
    get_request_recipients,
    is_locked_privileged_user,
    is_worker_receiving_requests,
    list_categories,
    list_currencies,
    list_departments,
    list_departments_for_requester,
    list_methods,
    list_queue,
    list_requests_for_requester,
    list_routable_handlers,
    list_urgencies,
    list_users,
    postpone_request,
    reassign_request,
    register_card,
    require_active_user,
    require_admin,
    require_fin_handler,
    resume_request,
    user_can_admin,
    user_can_handle_fin,
    return_to_queue,
    save_draft,
    set_own_department,
    take_in_work,
    validate_completion_payload,
    validate_create_payload,
)
from fin_requests.validation import (
    ValidationError,
    format_date_ru,
    parse_amount,
    parse_return_date,
    require_non_empty_text,
)

log = logging.getLogger("fin.telegram")

_PAGE_SIZE = 6


class TelegramFinAdapter:
    def __init__(self) -> None:
        self._bot: Any = None
        self._types: Any = None

    def enabled(self) -> bool:
        return bool(settings.tg_bot_token)

    def _init_bot(self) -> None:
        if self._bot is not None:
            return
        import telebot
        from telebot import types

        self._types = types
        self._bot = telebot.TeleBot(settings.tg_bot_token, parse_mode="HTML", threaded=True)
        self._register_handlers()

    def start_polling(self) -> None:
        if not self.enabled():
            log.info("FIN_TG_BOT_TOKEN not configured — Telegram adapter disabled.")
            return
        self._init_bot()
        log.info("Telegram bot polling started")
        self._bot.infinity_polling(skip_pending=False, timeout=25, long_polling_timeout=25)

    def stop(self) -> None:
        if self._bot is not None:
            try:
                self._bot.stop_polling()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Outbound methods called by BackgroundWorker
    # ------------------------------------------------------------------

    def _safe_send(self, chat_id: str | int, text: str, reply_markup: Any = None) -> Any:
        self._init_bot()
        return self._bot.send_message(
            chat_id=chat_id,
            text=text[:4000],
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )

    def _safe_edit(self, chat_id: str | int, message_id: int | str, text: str, reply_markup: Any = None) -> None:
        self._init_bot()
        try:
            self._bot.edit_message_text(
                text=text[:4000],
                chat_id=chat_id,
                message_id=int(message_id),
                parse_mode="HTML",
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return
            raise

    def send_new_request_to_fin(self, db: Any, req: FinRequest) -> None:
        workers = get_request_recipients(db)
        if not workers:
            log.warning("No enabled fin request recipients to notify for %s", req.id)
            return
        text = format_request_card_tg(req, for_fin=True)
        markup = self._fin_card_markup(req)
        for worker in workers:
            if not worker.tg_user_id:
                continue
            try:
                msg = self._safe_send(worker.tg_user_id, text, markup)
                register_card(
                    db,
                    request_id=req.id,
                    platform="telegram",
                    chat_id=str(worker.tg_user_id),
                    message_id=str(msg.message_id),
                    card_role="fin_worker",
                    user_id=worker.id,
                )
            except Exception:
                log.exception("Failed notifying fin worker user_id=%s about %s", worker.id, req.id)

    def send_request_edited_to_fin(self, db: Any, req: FinRequest, payload: dict[str, Any]) -> None:
        targets_by_id: dict[int, FinUser] = {}
        if req.assignee_user_id:
            assignee = db.get(FinUser, req.assignee_user_id)
            if assignee and assignee.is_active and assignee.tg_user_id:
                targets_by_id[assignee.id] = assignee
        for worker in get_request_recipients(db):
            if worker.tg_user_id:
                targets_by_id[worker.id] = worker
        if not targets_by_id:
            log.warning("No enabled fin recipients to notify about edit of %s", req.id)
            return
        editor_name = str(payload.get("editor_name") or req.requester_name)
        change_lines = format_edit_changes_html_lines(payload.get("changes") or {})
        lines = [
            "<b>✏️ Заявка изменена заявителем</b>",
            "",
            f"ID: <code>{html.escape(req.id)}</code>",
            f"Статус: {status_badge(req.status)}",
            f"Отдел: {html.escape(req.department_name)}",
            f"Срочность: {html.escape(req.urgency_name)}",
        ]
        dm_url = slack_dm_url(req)
        if dm_url:
            lines.append(f'Источник: Slack — <a href="{html.escape(dm_url)}">Ссылка на Slack DM</a>')
        lines.extend([
            "",
            f"Автор изменений: {html.escape(editor_name)}",
        ])
        if change_lines:
            lines.append("")
            lines.extend(f"• {line}" for line in change_lines)
        text = "\n".join(lines)
        kb = self._types.InlineKeyboardMarkup()
        kb.add(self._types.InlineKeyboardButton(f"Открыть {req.id}", callback_data=f"fc:{req.id}"))
        for worker in targets_by_id.values():
            try:
                self._safe_send(worker.tg_user_id, text, kb)
            except Exception:
                log.exception("Failed notifying fin worker user_id=%s about edit of %s", worker.id, req.id)

    def refresh_request_cards(self, db: Any, req: FinRequest) -> None:
        cards = [c for c in get_cards_for_request(db, req.id) if c.platform == "telegram"]
        for card in cards:
            is_fin = card.card_role == "fin_worker"
            text = format_request_card_tg(req, for_fin=is_fin)
            markup = self._fin_card_markup(req) if is_fin else self._requester_card_markup(req)
            try:
                self._safe_edit(card.chat_id, card.message_id, text, markup)
            except Exception:
                log.warning("Could not edit TG card %s/%s for %s", card.chat_id, card.message_id, req.id)

    def notify_requester(self, db: Any, req: FinRequest, event_kind: str, payload: dict[str, Any]) -> None:
        chat_id = req.source_chat_id or req.source_user_id
        if event_kind == "completed":
            self._safe_send(chat_id, format_completion_notice_tg(req))
            return
        if event_kind == "canceled":
            reason = html.escape(str(payload.get("reason") or req.cancel_reason))
            self._safe_send(chat_id, f"<b>Заявка {html.escape(req.id)} отменена ⛔</b>\n\n<b>Причина:</b> {reason}")
            return
        new_status = payload.get("status") or req.status
        req_id_esc = html.escape(req.id)
        if new_status == STATUS_IN_PROGRESS:
            header = f"<b>🔵 Вашу заявку {req_id_esc} взяли в работу</b>"
        elif new_status == STATUS_POSTPONED:
            header = f"<b>⏸ Вашу заявку {req_id_esc} отложили</b>"
        elif new_status == STATUS_QUEUED:
            header = f"<b>🟡 Вашу заявку {req_id_esc} вернули в очередь</b>"
        else:
            st_label = STATUS_LABELS.get(new_status, new_status)
            header = f"<b>Заявка {req_id_esc}:</b> {status_badge(new_status)} ({html.escape(st_label)})"
        lines = [header]
        if payload.get("assignee_name"):
            lines.append(f"<b>Ответственный:</b> {html.escape(str(payload['assignee_name']))}")
        if payload.get("postpone_until"):
            lines.append(f"<b>Отложена до:</b> {html.escape(format_date_ru(payload['postpone_until']))}")
        if payload.get("reason"):
            lines.append(f"<b>Причина:</b> {html.escape(str(payload['reason']))}")
        self._safe_send(chat_id, "\n".join(lines))

    def send_postpone_reminder(self, db: Any, req: FinRequest) -> None:
        targets = []
        if req.assignee_user_id:
            u = db.get(FinUser, req.assignee_user_id)
            if u and u.tg_user_id and is_worker_receiving_requests(db, u):
                targets = [u]
        if not targets:
            targets = [w for w in get_request_recipients(db) if w.tg_user_id]
        text = format_alert_no_requisites(
            "⏰ Срок отложенной заявки наступил",
            req=req,
            details=(
                f"Отложена до: {format_date_ru(req.postpone_until)}\n"
                f"Причина: {req.postpone_reason}\n\n"
                "Автоматический возврат в очередь не выполняется — откройте карточку и выберите действие."
            ),
        )
        kb = self._types.InlineKeyboardMarkup()
        kb.add(self._types.InlineKeyboardButton(f"Открыть {req.id}", callback_data=f"fc:{req.id}"))
        for user in targets:
            try:
                self._safe_send(user.tg_user_id, text, kb)
            except Exception:
                log.exception("Failed sending postpone reminder for %s to user %s", req.id, user.id)

    def send_admin_alert(self, db: Any, *, title: str, req: FinRequest | None = None, details: str = "") -> None:
        admins = [u for u in get_active_admins(db) if u.tg_user_id]
        if not admins:
            return
        text = format_alert_no_requisites(title, req=req, details=details)
        for admin in admins:
            try:
                self._safe_send(admin.tg_user_id, text)
            except Exception:
                log.exception("Failed sending admin alert to user %s", admin.id)

    # ------------------------------------------------------------------
    # Markup builders
    # ------------------------------------------------------------------

    def _main_menu_markup(self, user: FinUser) -> Any:
        t = self._types
        kb = t.ReplyKeyboardMarkup(resize_keyboard=True)
        kb.row("➕ Новая заявка", "📋 Мои заявки")
        if user_can_handle_fin(user):
            kb.row("📥 В очереди", "🔵 В работе")
            kb.row("⏸ Отложенные", "👤 Мои в работе")
            kb.row("✅ Выполненные", "⛔ Отмененные")
            kb.row("🔎 Поиск по ID")
        if user_can_admin(user):
            kb.row("⚙️ Админ-панель")
        return kb

    def _requester_card_markup(self, req: FinRequest) -> Any:
        if req.status not in EDITABLE_STATUSES or req.paid_at:
            return None
        t = self._types
        kb = t.InlineKeyboardMarkup(row_width=1)
        kb.add(t.InlineKeyboardButton("✏️ Изменить заявку", callback_data=f"req:edit:{req.id}:{req.version}"))
        return kb

    def _fin_card_markup(self, req: FinRequest) -> Any:
        t = self._types
        kb = t.InlineKeyboardMarkup(row_width=2)
        v = req.version
        if req.status == STATUS_QUEUED:
            kb.add(t.InlineKeyboardButton("✋ Взять в работу", callback_data=f"fa:take:{req.id}:{v}"))
            kb.row(
                t.InlineKeyboardButton("⏸ Отложить", callback_data=f"fa:post:{req.id}:{v}"),
                t.InlineKeyboardButton("⛔ Отменить", callback_data=f"fa:can:{req.id}:{v}"),
            )
        elif req.status == STATUS_IN_PROGRESS:
            kb.add(t.InlineKeyboardButton("✅ Выполнить / отбить", callback_data=f"fa:done:{req.id}:{v}"))
            kb.row(
                t.InlineKeyboardButton("⏸ Отложить", callback_data=f"fa:post:{req.id}:{v}"),
                t.InlineKeyboardButton("↩️ В очередь", callback_data=f"fa:ret:{req.id}:{v}"),
            )
            kb.row(
                t.InlineKeyboardButton("🔄 Переназначить", callback_data=f"fa:rea:{req.id}:{v}"),
                t.InlineKeyboardButton("⛔ Отменить", callback_data=f"fa:can:{req.id}:{v}"),
            )
        elif req.status == STATUS_POSTPONED:
            kb.add(t.InlineKeyboardButton("▶️ Возобновить", callback_data=f"fa:res:{req.id}:{v}"))
            kb.row(
                t.InlineKeyboardButton("↩️ В очередь", callback_data=f"fa:ret:{req.id}:{v}"),
                t.InlineKeyboardButton("⛔ Отменить", callback_data=f"fa:can:{req.id}:{v}"),
            )
        kb.add(t.InlineKeyboardButton("📜 История", callback_data=f"fa:hist:{req.id}"))
        return kb

    def _preview_markup(self, prefix: str, draft_version: int, *, show_dup_confirm: bool = False) -> Any:
        t = self._types
        kb = t.InlineKeyboardMarkup(row_width=2)
        if show_dup_confirm:
            kb.add(t.InlineKeyboardButton("⚠️ Подтвердить (проверил дубликат HASH)", callback_data=f"{prefix}:dup:{draft_version}"))
        else:
            kb.add(t.InlineKeyboardButton("✅ Подтвердить", callback_data=f"{prefix}:ok:{draft_version}"))
        kb.row(
            t.InlineKeyboardButton("✏️ Изменить", callback_data=f"{prefix}:edit"),
            t.InlineKeyboardButton("❌ Отменить", callback_data=f"{prefix}:cancel"),
        )
        return kb

    def _is_private(self, message: Any) -> bool:
        return getattr(getattr(message, "chat", None), "type", "") == "private"

    # ------------------------------------------------------------------
    # Handler registration
    # ------------------------------------------------------------------

    def _register_handlers(self) -> None:
        bot = self._bot
        t = self._types

        @bot.message_handler(commands=["start", "menu"])
        def cmd_start(message):
            if not self._is_private(message):
                bot.reply_to(message, "Финансовый бот работает только в личных сообщениях.")
                return
            tg_id = str(message.from_user.id)
            with SessionLocal() as db:
                clear_draft(db, "telegram", tg_id)
                try:
                    user = require_active_user(db, "telegram", tg_id)
                except FinError as exc:
                    self._safe_send(message.chat.id, f"⛔ {exc}")
                    return
                if not user.department_id:
                    self._ask_initial_department(db, message.chat.id, user)
                    return
                self._safe_send(
                    message.chat.id,
                    f"Здравствуйте, <b>{user.full_name}</b>!\n"
                    f"Роль: {ROLE_LABELS.get(user.role, user.role)}\n\n"
                    "Выберите действие в меню ниже:",
                    self._main_menu_markup(user),
                )

        @bot.message_handler(commands=["cancel"])
        def cmd_cancel(message):
            if not self._is_private(message):
                return
            tg_id = str(message.from_user.id)
            with SessionLocal() as db:
                clear_draft(db, "telegram", tg_id)
                try:
                    user = require_active_user(db, "telegram", tg_id)
                    self._safe_send(message.chat.id, "Текущее действие отменено.", self._main_menu_markup(user))
                except FinError:
                    self._safe_send(message.chat.id, "Отменено.")

        @bot.message_handler(func=lambda m: True, content_types=["photo", "document", "voice", "video", "sticker", "audio"])
        def on_media(message):
            if not self._is_private(message):
                return
            tg_id = str(message.from_user.id)
            with SessionLocal() as db:
                draft = get_draft(db, "telegram", tg_id)
                if draft is not None and draft.kind == "complete" and draft.step == "payment_hash":
                    # Optional file proof reference on completion (TZ section 4.2)
                    ref = _extract_file_ref(message)
                    payload = dict(draft.payload_json)
                    payload["payment_attachment_ref"] = ref
                    save_draft(
                        db, "telegram", tg_id, kind="complete", step="completion_comment",
                        payload=payload, chat_id=str(message.chat.id),
                        target_request_id=draft.target_request_id, target_version=draft.target_version,
                    )
                    self._safe_send(message.chat.id, f"Файл прикреплён ({ref}).\n\nВведите <b>комментарий выполненной задачи</b>:")
                    return
                if draft is not None and draft.kind in ("create", "edit") and draft.step == "requester_comment":
                    self._safe_send(message.chat.id, "Комментарий заявителя должен быть <b>только текстом</b>. Введите текстовое пояснение назначения платежа.")
                    return
                self._safe_send(message.chat.id, "Для подачи заявки используйте кнопку «➕ Новая заявка» — произвольные сообщения и вложения не создают заявку.")

        @bot.message_handler(func=lambda m: True, content_types=["text"])
        def on_text(message):
            if not self._is_private(message):
                return
            tg_id = str(message.from_user.id)
            text = (message.text or "").strip()
            chat_id = str(message.chat.id)

            menu_actions = {
                "➕ Новая заявка": lambda db, u: self._start_create_flow(db, chat_id, tg_id, u),
                "📋 Мои заявки": lambda db, u: self._show_my_requests(db, chat_id, tg_id),
                "📥 В очереди": lambda db, u: self._show_queue(db, chat_id, tg_id, STATUS_QUEUED, 0),
                "🔵 В работе": lambda db, u: self._show_queue(db, chat_id, tg_id, STATUS_IN_PROGRESS, 0),
                "⏸ Отложенные": lambda db, u: self._show_queue(db, chat_id, tg_id, STATUS_POSTPONED, 0),
                "✅ Выполненные": lambda db, u: self._show_queue(db, chat_id, tg_id, STATUS_COMPLETED, 0),
                "⛔ Отмененные": lambda db, u: self._show_queue(db, chat_id, tg_id, STATUS_CANCELED, 0),
                "👤 Мои в работе": lambda db, u: self._show_queue(db, chat_id, tg_id, STATUS_IN_PROGRESS, 0, mine_only=True),
                "🔎 Поиск по ID": lambda db, u: self._start_search(db, chat_id, tg_id),
                "⚙️ Админ-панель": lambda db, u: self._show_admin_home(db, chat_id, tg_id),
            }

            with SessionLocal() as db:
                try:
                    user = require_active_user(db, "telegram", tg_id)
                except FinError as exc:
                    self._safe_send(chat_id, f"⛔ {exc}")
                    return

                if text in menu_actions:
                    clear_draft(db, "telegram", tg_id)
                    try:
                        menu_actions[text](db, user)
                    except FinError as exc:
                        self._safe_send(chat_id, f"⛔ {exc}")
                    return

                draft = get_draft(db, "telegram", tg_id)
                if draft is None:
                    self._safe_send(
                        chat_id,
                        "Нельзя отправить заявку произвольным сообщением. Нажмите «➕ Новая заявка», чтобы заполнить форму.",
                        self._main_menu_markup(user),
                    )
                    return

                try:
                    self._handle_draft_text(db, chat_id, tg_id, user, draft, text)
                except FinError as exc:
                    self._safe_send(chat_id, f"⚠️ {exc}")
                except ValidationError as exc:
                    self._safe_send(chat_id, f"⚠️ {exc}")

        @bot.callback_query_handler(func=lambda call: True)
        def on_callback(call):
            tg_id = str(call.from_user.id)
            chat_id = str(call.message.chat.id)
            msg_id = call.message.message_id
            data = call.data or ""
            if getattr(call.message.chat, "type", "") != "private":
                bot.answer_callback_query(call.id, "Бот работает только в личных сообщениях.", show_alert=True)
                return

            with SessionLocal() as db:
                try:
                    self._handle_callback(db, call, tg_id, chat_id, msg_id, data)
                    bot.answer_callback_query(call.id)
                except (FinError, ValidationError) as exc:
                    bot.answer_callback_query(call.id, str(exc)[:190], show_alert=True)
                except Exception:
                    log.exception("Unhandled callback error data=%s", data)
                    bot.answer_callback_query(call.id, "Произошла ошибка. Попробуйте ещё раз.", show_alert=True)

    # ------------------------------------------------------------------
    # Initial department setup
    # ------------------------------------------------------------------

    def _ask_initial_department(self, db: Any, chat_id: str, user: FinUser | None = None) -> None:
        depts = list_departments(db) if (user and is_locked_privileged_user(user)) else list_departments_for_requester(db)
        if not depts:
            self._safe_send(chat_id, "Отделы ещё не настроены администратором. Обратитесь к админу.")
            return
        kb = self._types.InlineKeyboardMarkup(row_width=1)
        for d in depts:
            kb.add(self._types.InlineKeyboardButton(d.name, callback_data=f"initdep:{d.id}"))
        self._safe_send(chat_id, "Для завершения авторизации выберите ваш отдел:", kb)

    # ------------------------------------------------------------------
    # Requester: create request wizard
    # ------------------------------------------------------------------

    def _start_create_flow(self, db: Any, chat_id: str, tg_id: str, user: FinUser) -> None:
        if not user.department_id:
            self._ask_initial_department(db, chat_id, user)
            return
        cats = list_categories(db)
        if not (cats and list_methods(db) and list_currencies(db) and list_urgencies(db)):
            self._safe_send(chat_id, "Справочники ещё не заполнены администратором.")
            return
        save_draft(
            db, "telegram", tg_id, kind="create", step="category",
            payload={"department_id": user.department_id, "requester_name": user.full_name, "buyer_tag": user.buyer_tag},
            chat_id=chat_id,
        )
        self._prompt_create_step(db, chat_id, "category")

    def _prompt_create_step(self, db: Any, chat_id: str, step: str, payload: dict[str, Any] | None = None) -> None:
        t = self._types
        if step == "department":
            kb = t.InlineKeyboardMarkup(row_width=1)
            for d in list_departments_for_requester(db):
                kb.add(t.InlineKeyboardButton(d.name, callback_data=f"c:dep:{d.id}"))
            self._safe_send(chat_id, "Выберите <b>отдел</b>:", kb)
        elif step == "category":
            kb = t.InlineKeyboardMarkup(row_width=1)
            for c in list_categories(db):
                kb.add(t.InlineKeyboardButton(c.name, callback_data=f"c:cat:{c.id}"))
            self._safe_send(chat_id, "Шаг 1/7 — Выберите <b>категорию расхода</b>:", kb)
        elif step == "method":
            kb = t.InlineKeyboardMarkup(row_width=1)
            for m in list_methods(db):
                kb.add(t.InlineKeyboardButton(m.name, callback_data=f"c:met:{m.id}"))
            self._safe_send(chat_id, "Шаг 2/7 — Выберите <b>метод оплаты</b>:", kb)
        elif step == "currency":
            kb = t.InlineKeyboardMarkup(row_width=2)
            for c in list_currencies(db):
                label = f"{c.code} ({c.name})" if c.name else c.code
                kb.add(t.InlineKeyboardButton(label, callback_data=f"c:cur:{c.code}"))
            self._safe_send(chat_id, "Шаг 3/7 — Выберите <b>валюту заявки</b>:", kb)
        elif step == "amount":
            cur = (payload or {}).get("currency_code") or ""
            self._safe_send(chat_id, f"Шаг 4/7 — Введите <b>сумму</b> ({cur}, число больше нуля):")
        elif step == "urgency":
            kb = t.InlineKeyboardMarkup(row_width=1)
            for u in list_urgencies(db):
                kb.add(t.InlineKeyboardButton(u.name, callback_data=f"c:urg:{u.id}"))
            self._safe_send(chat_id, "Шаг 5/7 — Выберите <b>срочность</b>:", kb)
        elif step == "requisites":
            self._safe_send(chat_id, "Шаг 6/7 — Введите <b>реквизиты</b> (кошелёк / карта / счёт):")
        elif step == "requester_comment":
            self._safe_send(chat_id, "Шаг 7/7 — Введите <b>комментарий заявителя</b> (только текст — назначение платежа):")

    def _show_create_preview(self, db: Any, chat_id: str, tg_id: str, user: FinUser, payload: dict[str, Any]) -> None:
        clean = validate_create_payload(db, user, payload)
        draft = save_draft(
            db, "telegram", tg_id, kind="create", step="preview", payload=clean, chat_id=chat_id
        )
        self._safe_send(
            chat_id,
            format_draft_preview_tg(clean),
            self._preview_markup("c", draft.version),
        )

    def _advance_create(self, db: Any, chat_id: str, tg_id: str, user: FinUser, payload: dict[str, Any], next_step: str) -> None:
        editing = payload.pop("_editing_single", False)
        if editing:
            # Return directly to preview after editing a single field
            try:
                self._show_create_preview(db, chat_id, tg_id, user, payload)
                return
            except ValidationError:
                pass
        save_draft(db, "telegram", tg_id, kind="create", step=next_step, payload=payload, chat_id=chat_id)
        if next_step == "preview":
            self._show_create_preview(db, chat_id, tg_id, user, payload)
        else:
            self._prompt_create_step(db, chat_id, next_step, payload)

    def _show_my_requests(self, db: Any, chat_id: str, tg_id: str) -> None:
        items = list_requests_for_requester(db, "telegram", tg_id, limit=15)
        if not items:
            self._safe_send(chat_id, "У вас пока нет подтверждённых заявок.")
            return
        t = self._types
        kb = t.InlineKeyboardMarkup(row_width=1)
        for r in items:
            kb.add(t.InlineKeyboardButton(
                f"{r.id} | {STATUS_LABELS.get(r.status, r.status)} | {r.amount_str} {r.currency_code}",
                callback_data=f"req:view:{r.id}",
            ))
        self._safe_send(chat_id, "<b>Ваши последние заявки:</b>", kb)

    # ------------------------------------------------------------------
    # Requester: edit existing request (QUEUED / POSTPONED only)
    # ------------------------------------------------------------------

    def _start_edit_flow(self, db: Any, chat_id: str, tg_id: str, user: FinUser, request_id: str) -> None:
        req = get_request(db, request_id)
        if req is None or req.requester_user_id != user.id:
            raise FinError("Заявка не найдена.")
        if not can_requester_edit_request(req, user):
            raise ConflictError(
                f"Заявку {req.id} нельзя редактировать в статусе «{STATUS_LABELS.get(req.status, req.status)}». "
                "Доступно только для заявок «В очереди» и «Отложенные»."
            )
        payload = {
            "buyer_tag": req.buyer_tag or "",
            "category_id": req.category_id,
            "category_name": req.category_name,
            "method_id": req.method_id,
            "method_name": req.method_name,
            "currency_code": req.currency_code,
            "amount_str": req.amount_str,
            "amount_raw": req.amount_str,
            "urgency_id": req.urgency_id,
            "urgency_name": req.urgency_name,
            "requisites": req.requisites,
            "requester_comment": req.requester_comment,
        }
        draft = save_draft(
            db,
            "telegram",
            tg_id,
            kind="edit",
            step="menu",
            payload=payload,
            chat_id=chat_id,
            target_request_id=req.id,
            target_version=req.version,
        )
        self._show_edit_menu(chat_id, req, payload, draft.version)

    def _show_edit_menu(self, chat_id: str, req: FinRequest, payload: dict[str, Any], draft_version: int) -> None:
        t = self._types
        kb = t.InlineKeyboardMarkup(row_width=2)
        kb.row(
            t.InlineKeyboardButton("Категория", callback_data="ed:f:category"),
            t.InlineKeyboardButton("Метод", callback_data="ed:f:method"),
        )
        kb.row(
            t.InlineKeyboardButton("Валюта", callback_data="ed:f:currency"),
            t.InlineKeyboardButton("Сумма", callback_data="ed:f:amount"),
        )
        kb.row(
            t.InlineKeyboardButton("Срочность", callback_data="ed:f:urgency"),
            t.InlineKeyboardButton("Тэг баера", callback_data="ed:f:buyer_tag"),
        )
        kb.row(
            t.InlineKeyboardButton("Реквизиты", callback_data="ed:f:requisites"),
            t.InlineKeyboardButton("Комментарий", callback_data="ed:f:requester_comment"),
        )
        kb.add(t.InlineKeyboardButton("✅ Сохранить изменения", callback_data=f"ed:save:{draft_version}"))
        kb.add(t.InlineKeyboardButton("❌ Отменить", callback_data="ed:cancel"))
        self._safe_send(chat_id, format_edit_preview_tg(req, payload), kb)

    def _prompt_edit_field(self, db: Any, chat_id: str, fld: str, payload: dict[str, Any]) -> None:
        t = self._types
        if fld == "department":
            raise FinError("Отдел закреплён за вашим профилем и не меняется.")
        if fld == "category":
            kb = t.InlineKeyboardMarkup(row_width=1)
            for c in list_categories(db):
                kb.add(t.InlineKeyboardButton(c.name, callback_data=f"ed:cat:{c.id}"))
            kb.add(t.InlineKeyboardButton("⬅️ Назад", callback_data="ed:back"))
            self._safe_send(chat_id, "Выберите новую <b>категорию расхода</b>:", kb)
        elif fld == "method":
            kb = t.InlineKeyboardMarkup(row_width=1)
            for m in list_methods(db):
                kb.add(t.InlineKeyboardButton(m.name, callback_data=f"ed:met:{m.id}"))
            kb.add(t.InlineKeyboardButton("⬅️ Назад", callback_data="ed:back"))
            self._safe_send(chat_id, "Выберите новый <b>метод оплаты</b>:", kb)
        elif fld == "currency":
            kb = t.InlineKeyboardMarkup(row_width=2)
            for c in list_currencies(db):
                label = f"{c.code} ({c.name})" if c.name else c.code
                kb.add(t.InlineKeyboardButton(label, callback_data=f"ed:cur:{c.code}"))
            kb.add(t.InlineKeyboardButton("⬅️ Назад", callback_data="ed:back"))
            self._safe_send(chat_id, "Выберите новую <b>валюту заявки</b>:", kb)
        elif fld == "urgency":
            kb = t.InlineKeyboardMarkup(row_width=1)
            for u in list_urgencies(db):
                kb.add(t.InlineKeyboardButton(u.name, callback_data=f"ed:urg:{u.id}"))
            kb.add(t.InlineKeyboardButton("⬅️ Назад", callback_data="ed:back"))
            self._safe_send(chat_id, "Выберите новую <b>срочность</b>:", kb)
        elif fld == "amount":
            cur = payload.get("currency_code") or ""
            self._safe_send(chat_id, f"Введите новую <b>сумму</b> ({cur}, число больше нуля):")
        elif fld == "buyer_tag":
            self._safe_send(chat_id, "Введите новый <b>тэг баера</b> (или <code>-</code>, чтобы очистить):")
        elif fld == "requisites":
            self._safe_send(chat_id, "Введите новые <b>реквизиты</b> (кошелёк / карта / счёт):")
        elif fld == "requester_comment":
            self._safe_send(chat_id, "Введите новый <b>комментарий заявителя</b> (только текст):")

    # ------------------------------------------------------------------
    # Fin worker: queue, filters, search, cards
    # ------------------------------------------------------------------

    def _start_search(self, db: Any, chat_id: str, tg_id: str) -> None:
        require_fin_handler(db, "telegram", tg_id)
        save_draft(db, "telegram", tg_id, kind="search", step="id", payload={}, chat_id=chat_id)
        self._safe_send(chat_id, "Введите ID заявки (например: <code>FIN-0001</code>):")

    def _show_queue(
        self,
        db: Any,
        chat_id: str,
        tg_id: str,
        status: str,
        page: int,
        *,
        mine_only: bool = False,
        filters: dict[str, Any] | None = None,
    ) -> None:
        actor = require_fin_handler(db, "telegram", tg_id)
        flt = dict(filters or {})
        assignee_id = actor.id if mine_only else flt.get("assignee_id")
        items = list_queue(
            db,
            status=status,
            assignee_user_id=assignee_id,
            department_id=flt.get("department_id"),
            category_id=flt.get("category_id"),
            urgency_id=flt.get("urgency_id"),
            date_prefix=flt.get("date_prefix"),
            limit=_PAGE_SIZE,
            offset=max(0, page) * _PAGE_SIZE,
        )
        t = self._types
        title = "👤 Мои в работе" if mine_only else f"{status_badge(status)}"
        if not items:
            kb = t.InlineKeyboardMarkup()
            if not mine_only:
                kb.add(t.InlineKeyboardButton("🎛 Фильтры", callback_data=f"qf:{status}"))
            self._safe_send(chat_id, f"<b>{title}</b>\n\nЗаявок не найдено.", kb)
            return

        kb = t.InlineKeyboardMarkup(row_width=1)
        for r in items:
            fire = "🔥 " if r.is_urgent and r.status not in (STATUS_COMPLETED, STATUS_CANCELED) else ""
            kb.add(t.InlineKeyboardButton(
                f"{fire}{r.id} | {r.amount_str} {r.currency_code} | {r.department_name[:18]}",
                callback_data=f"fc:{r.id}",
            ))
        nav = []
        prefix = "q:mine" if mine_only else f"q:{status}"
        if page > 0:
            nav.append(t.InlineKeyboardButton("⬅️ Назад", callback_data=f"{prefix}:{page - 1}"))
        if len(items) == _PAGE_SIZE:
            nav.append(t.InlineKeyboardButton("Вперёд ➡️", callback_data=f"{prefix}:{page + 1}"))
        if nav:
            kb.row(*nav)
        if not mine_only:
            kb.add(t.InlineKeyboardButton("🎛 Фильтры", callback_data=f"qf:{status}"))
        self._safe_send(chat_id, f"<b>{title}</b> (стр. {page + 1})", kb)

    def _send_fin_card(self, db: Any, chat_id: str, tg_id: str, request_id: str) -> None:
        actor = require_fin_handler(db, "telegram", tg_id)
        req = get_request(db, request_id)
        if req is None:
            self._safe_send(chat_id, f"Заявка <code>{request_id}</code> не найдена.")
            return
        msg = self._safe_send(chat_id, format_request_card_tg(req, for_fin=True), self._fin_card_markup(req))
        register_card(
            db,
            request_id=req.id,
            platform="telegram",
            chat_id=chat_id,
            message_id=str(msg.message_id),
            card_role="fin_worker",
            user_id=actor.id,
        )

    # ------------------------------------------------------------------
    # Admin / CFO panel
    # ------------------------------------------------------------------

    def _show_admin_home(self, db: Any, chat_id: str, tg_id: str) -> None:
        require_admin(db, "telegram", tg_id)
        t = self._types
        kb = t.InlineKeyboardMarkup(row_width=2)
        kb.row(
            t.InlineKeyboardButton("🏢 Отделы", callback_data="adm:dep"),
            t.InlineKeyboardButton("📂 Категории", callback_data="adm:cat"),
        )
        kb.row(
            t.InlineKeyboardButton("💳 Методы оплаты", callback_data="adm:met"),
            t.InlineKeyboardButton("💱 Валюты", callback_data="adm:cur"),
        )
        kb.row(
            t.InlineKeyboardButton("⚡ Срочности", callback_data="adm:urg"),
            t.InlineKeyboardButton("👥 Пользователи", callback_data="adm:usr"),
        )
        kb.add(t.InlineKeyboardButton("📨 Кто получает заявки", callback_data="adm:route"))
        self._safe_send(chat_id, "<b>⚙️ Админ-панель (Admin / CFO)</b>\n\nВыберите справочник для редактирования:", kb)

    def _render_worker_routing(self, db: Any) -> tuple[str, Any]:
        t = self._types
        handlers = list_routable_handlers(db)
        role_tags = {"admin": "Админ", "cfo": "CFO", "fin_worker": "Фин"}
        kb = t.InlineKeyboardMarkup(row_width=1)
        enabled_count = 0
        lines = [
            "<b>📨 Кто получает заявки</b>",
            "",
            "Нажмите на пользователя, чтобы включить (✅) или выключить (⬜) уведомления о заявках.",
            "• <b>Финсотрудник</b>: выключение отключает уведомления, взятие новых заявок и переназначение.",
            "• <b>Админ / CFO</b>: выключение отключает уведомления о заявках и переназначение, "
            "но сохраняет доступ к очереди и системным оповещениям.",
        ]
        if not handlers:
            lines.append("")
            lines.append("<i>В fin_requests/privileged_users.py нет активных обработчиков.</i>")
        else:
            for worker, is_on in handlers:
                if is_on:
                    enabled_count += 1
                mark = "✅" if is_on else "⬜"
                role_tag = role_tags.get(worker.role, worker.role)
                channels = []
                if worker.tg_user_id:
                    channels.append("TG")
                if worker.slack_user_id:
                    channels.append("Slack")
                ch_label = f" ({'+'.join(channels)})" if channels else " (нет ID)"
                kb.add(t.InlineKeyboardButton(
                    f"{mark} {worker.full_name} · {role_tag}{ch_label}",
                    callback_data=f"adm:route:tog:{worker.id}",
                ))
            if enabled_count == 0:
                lines.append("")
                lines.append("⚠️ <b>Сейчас никто не получает уведомления о новых заявках.</b>")
        kb.add(t.InlineKeyboardButton("⬅️ В админ-панель", callback_data="adm:home"))
        return "\n".join(lines), kb

    def _show_worker_routing(
        self, db: Any, chat_id: str, tg_id: str, *, edit_message_id: int | None = None
    ) -> None:
        require_admin(db, "telegram", tg_id)
        text, kb = self._render_worker_routing(db)
        if edit_message_id is not None:
            self._safe_edit(chat_id, edit_message_id, text, kb)
        else:
            self._safe_send(chat_id, text, kb)

    def _prompt_new_user_department(self, db: Any, chat_id: str) -> None:
        kb = self._types.InlineKeyboardMarkup(row_width=1)
        depts = list_departments_for_requester(db, active_only=False)
        for d in depts:
            kb.add(self._types.InlineKeyboardButton(d.name, callback_data=f"adm:newu:d:{d.id}"))
        kb.add(self._types.InlineKeyboardButton("Без отдела (выберет сам)", callback_data="adm:newu:d:0"))
        self._safe_send(chat_id, "Выберите <b>отдел</b> заявителя (финансовый отдел недоступен):", kb)

    def _show_admin_list(self, db: Any, chat_id: str, tg_id: str, sec: str) -> None:
        require_admin(db, "telegram", tg_id)
        t = self._types
        kb = t.InlineKeyboardMarkup(row_width=1)
        titles = {
            "dep": "🏢 Отделы",
            "cat": "📂 Категории расхода",
            "met": "💳 Методы оплаты",
            "cur": "💱 Валюты",
            "urg": "⚡ Срочности",
            "usr": "👥 Пользователи (Allowlist)",
        }
        if sec == "dep":
            for item in list_departments(db, active_only=False):
                mark = "✅" if item.is_active else "🚫"
                kb.add(t.InlineKeyboardButton(f"{mark} {item.name}", callback_data=f"adm:dep:v:{item.id}"))
        elif sec == "cat":
            for item in list_categories(db, active_only=False):
                mark = "✅" if item.is_active else "🚫"
                kb.add(t.InlineKeyboardButton(f"{mark} {item.name}", callback_data=f"adm:cat:v:{item.id}"))
        elif sec == "met":
            for item in list_methods(db, active_only=False):
                mark = "✅" if item.is_active else "🚫"
                h = " [HASH]" if item.requires_hash else ""
                kb.add(t.InlineKeyboardButton(f"{mark} {item.name}{h}", callback_data=f"adm:met:v:{item.id}"))
        elif sec == "cur":
            for item in list_currencies(db, active_only=False):
                mark = "✅" if item.is_active else "🚫"
                kb.add(t.InlineKeyboardButton(f"{mark} {item.code} (знаков: {item.decimals})", callback_data=f"adm:cur:v:{item.id}"))
        elif sec == "urg":
            for item in list_urgencies(db, active_only=False):
                mark = "✅" if item.is_active else "🚫"
                u = " 🔥" if item.is_urgent else ""
                kb.add(t.InlineKeyboardButton(f"{mark} {item.name} (prio {item.priority}){u}", callback_data=f"adm:urg:v:{item.id}"))
        elif sec == "usr":
            for item in list_users(db, active_only=False):
                mark = "🔒" if is_locked_privileged_user(item) else ("✅" if item.is_active else "🚫")
                kb.add(t.InlineKeyboardButton(
                    f"{mark} {item.full_name} [{item.role}]", callback_data=f"adm:usr:v:{item.id}"
                ))
        add_label = "➕ Добавить заявителя" if sec == "usr" else "➕ Добавить"
        kb.add(t.InlineKeyboardButton(add_label, callback_data=f"adm:{sec}:add"))
        kb.add(t.InlineKeyboardButton("⬅️ В админ-панель", callback_data="adm:home"))
        self._safe_send(chat_id, f"<b>{titles.get(sec, sec)}</b>", kb)

    def _show_admin_item(self, db: Any, chat_id: str, tg_id: str, sec: str, item_id: int) -> None:
        require_admin(db, "telegram", tg_id)
        t = self._types
        kb = t.InlineKeyboardMarkup(row_width=2)
        if sec == "dep":
            item = db.get(FinDepartment, item_id)
            if not item:
                return
            kb.add(t.InlineKeyboardButton("✏️ Переименовать", callback_data=f"adm:dep:ren:{item.id}"))
            kb.add(t.InlineKeyboardButton("🚫 Деактивировать" if item.is_active else "✅ Активировать", callback_data=f"adm:dep:tog:{item.id}"))
            kb.add(t.InlineKeyboardButton("🗑 Удалить", callback_data=f"adm:dep:del:{item.id}"))
            text = f"<b>Отдел:</b> {item.name}\nСтатус: {'Активен' if item.is_active else 'Отключён'}"
        elif sec == "cat":
            item = db.get(FinExpenseCategory, item_id)
            if not item:
                return
            kb.add(t.InlineKeyboardButton("✏️ Переименовать", callback_data=f"adm:cat:ren:{item.id}"))
            kb.add(t.InlineKeyboardButton("🚫 Деактивировать" if item.is_active else "✅ Активировать", callback_data=f"adm:cat:tog:{item.id}"))
            text = f"<b>Категория:</b> {item.name}\nСтатус: {'Активна' if item.is_active else 'Отключена'}"
        elif sec == "met":
            item = db.get(FinPaymentMethod, item_id)
            if not item:
                return
            kb.add(t.InlineKeyboardButton("✏️ Переименовать", callback_data=f"adm:met:ren:{item.id}"))
            kb.add(t.InlineKeyboardButton("HASH: выкл" if item.requires_hash else "HASH: вкл", callback_data=f"adm:met:hash:{item.id}"))
            kb.add(t.InlineKeyboardButton("🚫 Деактивировать" if item.is_active else "✅ Активировать", callback_data=f"adm:met:tog:{item.id}"))
            text = (
                f"<b>Метод:</b> {item.name}\n"
                f"Требует HASH: {'Да' if item.requires_hash else 'Нет (иной идентификатор/файл)'}\n"
                f"Статус: {'Активен' if item.is_active else 'Отключён'}"
            )
        elif sec == "cur":
            item = db.get(FinCurrency, item_id)
            if not item:
                return
            kb.add(t.InlineKeyboardButton("✏️ Знаков после запятой", callback_data=f"adm:cur:dec:{item.id}"))
            kb.add(t.InlineKeyboardButton("🚫 Деактивировать" if item.is_active else "✅ Активировать", callback_data=f"adm:cur:tog:{item.id}"))
            text = f"<b>Валюта:</b> {item.code} ({item.name})\nЗнаков после запятой: {item.decimals}\nСтатус: {'Активна' if item.is_active else 'Отключена'}"
        elif sec == "urg":
            item = db.get(FinUrgency, item_id)
            if not item:
                return
            kb.add(t.InlineKeyboardButton("✏️ Название", callback_data=f"adm:urg:ren:{item.id}"))
            kb.add(t.InlineKeyboardButton("✏️ Приоритет", callback_data=f"adm:urg:pri:{item.id}"))
            kb.add(t.InlineKeyboardButton("🔥 Срочная: выкл" if item.is_urgent else "🔥 Срочная: вкл", callback_data=f"adm:urg:flg:{item.id}"))
            kb.add(t.InlineKeyboardButton("🚫 Деактивировать" if item.is_active else "✅ Активировать", callback_data=f"adm:urg:tog:{item.id}"))
            text = (
                f"<b>Срочность:</b> {item.name}\n"
                f"Приоритет (больше = выше): {item.priority}\n"
                f"Срочное оповещение: {'Да' if item.is_urgent else 'Нет'}\n"
                f"Статус: {'Активна' if item.is_active else 'Отключена'}"
            )
        elif sec == "usr":
            item = db.get(FinUser, item_id)
            if not item:
                return
            dept_name = item.department.name if item.department else "—"
            locked = is_locked_privileged_user(item)
            if not locked:
                kb.row(
                    t.InlineKeyboardButton("✏️ ФИО", callback_data=f"adm:usr:f:{item.id}:name"),
                    t.InlineKeyboardButton("🏷 Тэг баера", callback_data=f"adm:usr:f:{item.id}:tag"),
                )
                kb.row(
                    t.InlineKeyboardButton("TG ID", callback_data=f"adm:usr:f:{item.id}:tg"),
                    t.InlineKeyboardButton("Slack ID", callback_data=f"adm:usr:f:{item.id}:sl"),
                )
                kb.add(t.InlineKeyboardButton("Отдел", callback_data=f"adm:usr:f:{item.id}:dept"))
                kb.row(
                    t.InlineKeyboardButton("🚫 Заблокировать" if item.is_active else "✅ Активировать", callback_data=f"adm:usr:f:{item.id}:tog"),
                    t.InlineKeyboardButton("🗑 Удалить", callback_data=f"adm:usr:del:{item.id}"),
                )
            else:
                kb.add(t.InlineKeyboardButton("Отдел", callback_data=f"adm:usr:f:{item.id}:dept"))
            lock_note = (
                "\n\n🔒 <i>ФИО, ID, роль и статус этого пользователя задаются в "
                "fin_requests/privileged_users.py (отдел можно назначить здесь).</i>"
                if locked
                else ""
            )
            routing_line = ""
            if locked and item.role in ("fin_worker", "cfo", "admin"):
                rec_on = is_worker_receiving_requests(db, item)
                routing_line = f"\nУведомления о заявках: {'✅ Вкл' if rec_on else '⬜ Выкл'}"
                kb.add(t.InlineKeyboardButton("📨 Настроить получение заявок", callback_data="adm:route"))
            text = (
                f"<b>Пользователь:</b> {item.full_name}\n"
                f"Роль: {ROLE_LABELS.get(item.role, item.role)}\n"
                f"Отдел: {dept_name}\n"
                f"Тэг баера: {item.buyer_tag or '—'}\n"
                f"TG ID: <code>{item.tg_user_id or '—'}</code>\n"
                f"Slack ID: <code>{item.slack_user_id or '—'}</code>\n"
                f"Статус: {'Активен' if item.is_active else 'Заблокирован'}"
                f"{routing_line}"
                f"{lock_note}"
            )
        else:
            return
        kb.add(t.InlineKeyboardButton("⬅️ Назад к списку", callback_data=f"adm:{sec}"))
        self._safe_send(chat_id, text, kb)

    # ------------------------------------------------------------------
    # Text handler for active drafts
    # ------------------------------------------------------------------

    def _handle_draft_text(self, db: Any, chat_id: str, tg_id: str, user: FinUser, draft: Any, text: str) -> None:
        payload = dict(draft.payload_json or {})

        if draft.kind == "search":
            clear_draft(db, "telegram", tg_id)
            self._send_fin_card(db, chat_id, tg_id, text.strip().upper())
            return

        if draft.kind == "create":
            if draft.step == "amount":
                cur_code = payload.get("currency_code") or ""
                cur = next((c for c in list_currencies(db) if c.code == cur_code), None)
                if cur is None:
                    raise ValidationError("Валюта не выбрана.")
                canonical, _ = parse_amount(text, cur.decimals)
                payload["amount_str"] = canonical
                payload["amount_raw"] = canonical
                self._advance_create(db, chat_id, tg_id, user, payload, "urgency")
                return
            if draft.step == "requisites":
                payload["requisites"] = require_non_empty_text(text, "Реквизиты", max_len=2000)
                self._advance_create(db, chat_id, tg_id, user, payload, "requester_comment")
                return
            if draft.step == "requester_comment":
                payload["requester_comment"] = require_non_empty_text(text, "Комментарий заявителя", max_len=2000)
                self._advance_create(db, chat_id, tg_id, user, payload, "preview")
                return
            self._safe_send(chat_id, "Пожалуйста, выберите вариант с помощью кнопок выше или /cancel.")
            return

        if draft.kind == "edit":
            req = get_request(db, draft.target_request_id or "")
            if req is None or req.requester_user_id != user.id:
                clear_draft(db, "telegram", tg_id)
                raise FinError("Заявка не найдена.")
            if draft.step == "amount":
                cur_code = payload.get("currency_code") or req.currency_code
                cur = next((c for c in list_currencies(db) if c.code == cur_code), None)
                if cur is None:
                    raise ValidationError("Валюта не выбрана.")
                canonical, _ = parse_amount(text, cur.decimals)
                payload["amount_str"] = canonical
                payload["amount_raw"] = canonical
            elif draft.step == "buyer_tag":
                payload["buyer_tag"] = "" if text.strip() == "-" else text.strip()[:100]
            elif draft.step == "requisites":
                payload["requisites"] = require_non_empty_text(text, "Реквизиты", max_len=2000)
            elif draft.step == "requester_comment":
                payload["requester_comment"] = require_non_empty_text(text, "Комментарий заявителя", max_len=2000)
            else:
                self._safe_send(chat_id, "Выберите поле кнопками выше или нажмите «Сохранить изменения» / /cancel.")
                return
            new_draft = save_draft(
                db, "telegram", tg_id, kind="edit", step="menu",
                payload=payload, chat_id=chat_id,
                target_request_id=draft.target_request_id, target_version=draft.target_version,
            )
            self._show_edit_menu(chat_id, req, payload, new_draft.version)
            return

        if draft.kind == "complete":
            req = get_request(db, draft.target_request_id or "")
            if req is None:
                clear_draft(db, "telegram", tg_id)
                raise ValidationError("Заявка не найдена.")
            if draft.step == "fact_amount":
                cur_code = payload.get("actual_currency_code") or req.currency_code
                cur = next((c for c in list_currencies(db) if c.code == cur_code), None)
                if cur is None:
                    raise ValidationError("Фактическая валюта не найдена.")
                canonical, dec = parse_amount(text, cur.decimals)
                payload["fact_amount_str"] = canonical
                payload["fact_amount_raw"] = canonical
                from decimal import Decimal

                differs = (cur_code != req.currency_code) or (dec != Decimal(req.amount_str))
                if differs:
                    save_draft(db, "telegram", tg_id, kind="complete", step="amount_diff_reason",
                               payload=payload, chat_id=chat_id, target_request_id=req.id, target_version=draft.target_version)
                    self._safe_send(chat_id, "Фактическая сумма или валюта отличается от запрошенной.\nУкажите <b>причину расхождения</b>:")
                else:
                    payload["amount_diff_reason"] = ""
                    self._prompt_completion_hash(db, chat_id, tg_id, req, payload, draft.target_version)
                return
            if draft.step == "amount_diff_reason":
                payload["amount_diff_reason"] = require_non_empty_text(text, "Причина расхождения", max_len=1000)
                self._prompt_completion_hash(db, chat_id, tg_id, req, payload, draft.target_version)
                return
            if draft.step == "payment_hash":
                payload["payment_hash"] = require_non_empty_text(text, "HASH / подтверждение", max_len=500)
                save_draft(db, "telegram", tg_id, kind="complete", step="completion_comment",
                           payload=payload, chat_id=chat_id, target_request_id=req.id, target_version=draft.target_version)
                self._safe_send(chat_id, "Введите <b>комментарий выполненной задачи</b>:")
                return
            if draft.step == "completion_comment":
                payload["completion_comment"] = require_non_empty_text(text, "Комментарий выполненной задачи", max_len=2000)
                clean = validate_completion_payload(db, req, payload)
                new_draft = save_draft(db, "telegram", tg_id, kind="complete", step="preview",
                                       payload=clean, chat_id=chat_id, target_request_id=req.id, target_version=draft.target_version)
                self._safe_send(
                    chat_id,
                    format_completion_preview_tg(req, clean),
                    self._preview_markup("done", new_draft.version, show_dup_confirm=bool(clean["duplicate_hash_ids"])),
                )
                return
            return

        if draft.kind == "postpone":
            if draft.step == "reason":
                payload["reason"] = require_non_empty_text(text, "Причина отложения", max_len=1000)
                save_draft(db, "telegram", tg_id, kind="postpone", step="date",
                           payload=payload, chat_id=chat_id, target_request_id=draft.target_request_id, target_version=draft.target_version)
                self._safe_send(chat_id, "Укажите <b>дату возврата</b> к обработке (ДД.ММ.ГГГГ):")
                return
            if draft.step == "date":
                parse_return_date(text)
                req = postpone_request(
                    db, platform="telegram", external_user_id=tg_id,
                    request_id=draft.target_request_id or "",
                    reason=payload.get("reason") or "",
                    return_date_raw=text,
                    expected_version=draft.target_version,
                )
                clear_draft(db, "telegram", tg_id)
                self._safe_send(chat_id, f"Заявка <b>{req.id}</b> отложена до {format_date_ru(req.postpone_until)}.")
                return

        if draft.kind == "cancel":
            req = cancel_request(
                db, platform="telegram", external_user_id=tg_id,
                request_id=draft.target_request_id or "",
                reason=text,
                expected_version=draft.target_version,
            )
            clear_draft(db, "telegram", tg_id)
            self._safe_send(chat_id, f"Заявка <b>{req.id}</b> отменена.")
            return

        if draft.kind == "return_queue":
            req = return_to_queue(
                db, platform="telegram", external_user_id=tg_id,
                request_id=draft.target_request_id or "",
                reason=text,
                expected_version=draft.target_version,
            )
            clear_draft(db, "telegram", tg_id)
            self._safe_send(chat_id, f"Заявка <b>{req.id}</b> возвращена в очередь.")
            return

        if draft.kind == "reassign" and draft.step == "reason":
            req = reassign_request(
                db, platform="telegram", external_user_id=tg_id,
                request_id=draft.target_request_id or "",
                new_assignee_user_id=int(payload["new_assignee_id"]),
                reason=text,
                expected_version=draft.target_version,
            )
            clear_draft(db, "telegram", tg_id)
            self._safe_send(chat_id, f"Заявка <b>{req.id}</b> переназначена на <b>{req.assignee_name}</b>.")
            return

        if draft.kind == "admin":
            self._handle_admin_draft_text(db, chat_id, tg_id, draft, text)

    def _prompt_completion_hash(
        self, db: Any, chat_id: str, tg_id: str, req: FinRequest, payload: dict[str, Any], target_version: int | None
    ) -> None:
        save_draft(db, "telegram", tg_id, kind="complete", step="payment_hash",
                   payload=payload, chat_id=chat_id, target_request_id=req.id, target_version=target_version)
        if req.requires_hash:
            self._safe_send(chat_id, "Введите обязательный <b>HASH / идентификатор транзакции</b>:")
        else:
            self._safe_send(chat_id, "Введите <b>подтверждение оплаты</b> (номер платежа/ссылку) или отправьте файл/скриншот:")

    def _handle_admin_draft_text(self, db: Any, chat_id: str, tg_id: str, draft: Any, text: str) -> None:
        require_admin(db, "telegram", tg_id)
        p = dict(draft.payload_json or {})
        step = draft.step

        if step == "add_dep":
            item = admin_create_department(db, "telegram", tg_id, text)
            clear_draft(db, "telegram", tg_id)
            self._safe_send(chat_id, f"✅ Отдел «{item.name}» добавлен.")
            self._show_admin_list(db, chat_id, tg_id, "dep")
        elif step == "ren_dep":
            item = admin_update_department(db, "telegram", tg_id, int(p["id"]), name=text)
            clear_draft(db, "telegram", tg_id)
            self._show_admin_item(db, chat_id, tg_id, "dep", item.id)
        elif step == "add_cat":
            item = admin_create_category(db, "telegram", tg_id, text)
            clear_draft(db, "telegram", tg_id)
            self._show_admin_list(db, chat_id, tg_id, "cat")
        elif step == "ren_cat":
            item = admin_update_category(db, "telegram", tg_id, int(p["id"]), name=text)
            clear_draft(db, "telegram", tg_id)
            self._show_admin_item(db, chat_id, tg_id, "cat", item.id)
        elif step == "add_met_name":
            p["name"] = require_non_empty_text(text, "Название метода")
            save_draft(db, "telegram", tg_id, kind="admin", step="add_met_hash", payload=p, chat_id=chat_id)
            kb = self._types.InlineKeyboardMarkup(row_width=2)
            kb.row(
                self._types.InlineKeyboardButton("Да, нужен HASH", callback_data="adm:newm:h:1"),
                self._types.InlineKeyboardButton("Нет (номер/файл)", callback_data="adm:newm:h:0"),
            )
            self._safe_send(chat_id, "Для этого метода оплаты обязателен <b>HASH транзакции</b>?", kb)
        elif step == "ren_met":
            item = admin_update_method(db, "telegram", tg_id, int(p["id"]), name=text)
            clear_draft(db, "telegram", tg_id)
            self._show_admin_item(db, chat_id, tg_id, "met", item.id)
        elif step == "add_cur_code":
            p["code"] = text.strip().upper()
            save_draft(db, "telegram", tg_id, kind="admin", step="add_cur_dec", payload=p, chat_id=chat_id)
            self._safe_send(chat_id, f"Сколько знаков после запятой разрешить для <b>{p['code']}</b>? (0–8, обычно 2):")
        elif step == "add_cur_dec":
            item = admin_create_currency(db, "telegram", tg_id, p["code"], text)
            clear_draft(db, "telegram", tg_id)
            self._show_admin_list(db, chat_id, tg_id, "cur")
        elif step == "edit_cur_dec":
            item = admin_update_currency(db, "telegram", tg_id, int(p["id"]), decimals=text)
            clear_draft(db, "telegram", tg_id)
            self._show_admin_item(db, chat_id, tg_id, "cur", item.id)
        elif step == "add_urg_name":
            p["name"] = require_non_empty_text(text, "Название срочности")
            save_draft(db, "telegram", tg_id, kind="admin", step="add_urg_pri", payload=p, chat_id=chat_id)
            self._safe_send(chat_id, "Введите числовой <b>приоритет</b> (чем больше, тем выше в очереди, например 10/20/30):")
        elif step == "add_urg_pri":
            try:
                p["priority"] = int(text.strip())
            except ValueError:
                raise ValidationError("Приоритет должен быть целым числом (например: 10, 20, 30).") from None
            save_draft(db, "telegram", tg_id, kind="admin", step="add_urg_flag", payload=p, chat_id=chat_id)
            kb = self._types.InlineKeyboardMarkup(row_width=2)
            kb.row(
                self._types.InlineKeyboardButton("Да, срочная 🔥", callback_data="adm:newg:u:1"),
                self._types.InlineKeyboardButton("Нет, обычная", callback_data="adm:newg:u:0"),
            )
            self._safe_send(chat_id, "Помечать заявки с этой срочностью как <b>срочные</b>?", kb)
        elif step == "ren_urg":
            item = admin_update_urgency(db, "telegram", tg_id, int(p["id"]), name=text)
            clear_draft(db, "telegram", tg_id)
            self._show_admin_item(db, chat_id, tg_id, "urg", item.id)
        elif step == "pri_urg":
            item = admin_update_urgency(db, "telegram", tg_id, int(p["id"]), priority=text)
            clear_draft(db, "telegram", tg_id)
            self._show_admin_item(db, chat_id, tg_id, "urg", item.id)
        elif step == "add_usr_name":
            p["full_name"] = require_non_empty_text(text, "ФИО")
            save_draft(db, "telegram", tg_id, kind="admin", step="add_usr_tg", payload=p, chat_id=chat_id)
            self._safe_send(chat_id, "Введите <b>Telegram user_id</b> (или <code>-</code>, если только Slack):")
        elif step == "add_usr_tg":
            p["tg_user_id"] = None if text.strip() == "-" else text.strip()
            save_draft(db, "telegram", tg_id, kind="admin", step="add_usr_sl", payload=p, chat_id=chat_id)
            self._safe_send(chat_id, "Введите <b>Slack user_id</b> (например U01234ABCDE, или <code>-</code>, если только TG):")
        elif step == "add_usr_sl":
            p["slack_user_id"] = None if text.strip() == "-" else text.strip()
            save_draft(db, "telegram", tg_id, kind="admin", step="add_usr_tag", payload=p, chat_id=chat_id)
            self._safe_send(chat_id, "Введите <b>Тэг баера</b> (или <code>-</code>, чтобы оставить пустой):")
        elif step == "add_usr_tag":
            p["buyer_tag"] = "" if text.strip() == "-" else text.strip()
            p["role"] = "requester"
            save_draft(db, "telegram", tg_id, kind="admin", step="add_usr_dept", payload=p, chat_id=chat_id)
            self._prompt_new_user_department(db, chat_id)
        elif step == "add_usr_role":
            p["role"] = "requester"
            save_draft(db, "telegram", tg_id, kind="admin", step="add_usr_dept", payload=p, chat_id=chat_id)
            self._prompt_new_user_department(db, chat_id)
        elif step == "edit_usr_field":
            uid = int(p["id"])
            fld = p["field"]
            kwargs: dict[str, Any] = {}
            if fld == "name":
                kwargs["full_name"] = text
            elif fld == "tag":
                kwargs["buyer_tag"] = text
            elif fld == "tg":
                kwargs["tg_user_id"] = text
            elif fld == "sl":
                kwargs["slack_user_id"] = text
            admin_update_user(db, "telegram", tg_id, uid, **kwargs)
            clear_draft(db, "telegram", tg_id)
            self._show_admin_item(db, chat_id, tg_id, "usr", uid)

    # ------------------------------------------------------------------
    # Callback handler
    # ------------------------------------------------------------------

    def _handle_callback(self, db: Any, call: Any, tg_id: str, chat_id: str, msg_id: int, data: str) -> None:
        t = self._types
        parts = data.split(":")

        if parts[0] == "initdep":
            user = set_own_department(db, "telegram", tg_id, int(parts[1]))
            self._safe_send(chat_id, f"Отдел сохранён: <b>{user.department.name if user.department else ''}</b>.", self._main_menu_markup(user))
            return

        user = require_active_user(db, "telegram", tg_id)

        if parts[0] == "req" and parts[1] == "view":
            req = get_request(db, parts[2])
            if req is None or req.requester_user_id != user.id:
                raise FinError("Заявка не найдена.")
            msg = self._safe_send(chat_id, format_request_card_tg(req, for_fin=False), self._requester_card_markup(req))
            register_card(db, request_id=req.id, platform="telegram", chat_id=chat_id,
                          message_id=str(msg.message_id), card_role="requester", user_id=user.id)
            return

        if parts[0] == "req" and parts[1] == "edit":
            self._start_edit_flow(db, chat_id, tg_id, user, parts[2])
            return

        if parts[0] == "ed":
            self._handle_edit_cb(db, chat_id, tg_id, user, parts)
            return

        if parts[0] == "c":
            self._handle_create_cb(db, chat_id, tg_id, user, parts)
            return

        if parts[0] == "q":
            if parts[1] == "mine":
                self._show_queue(db, chat_id, tg_id, STATUS_IN_PROGRESS, int(parts[2]), mine_only=True)
            else:
                self._show_queue(db, chat_id, tg_id, parts[1], int(parts[2]))
            return

        if parts[0] == "qf":
            status = parts[1]
            require_fin_handler(db, "telegram", tg_id)
            kb = t.InlineKeyboardMarkup(row_width=1)
            for d in list_departments(db):
                kb.add(t.InlineKeyboardButton(f"Отдел: {d.name}", callback_data=f"qset:{status}:dep:{d.id}"))
            for u in list_urgencies(db):
                kb.add(t.InlineKeyboardButton(f"Срочность: {u.name}", callback_data=f"qset:{status}:urg:{u.id}"))
            for c in list_categories(db):
                kb.add(t.InlineKeyboardButton(f"Категория: {c.name}", callback_data=f"qset:{status}:cat:{c.id}"))
            for w in get_active_fin_workers(db):
                kb.add(t.InlineKeyboardButton(f"Ответств.: {w.full_name}", callback_data=f"qset:{status}:asg:{w.id}"))
            kb.add(t.InlineKeyboardButton("Сбросить фильтры", callback_data=f"q:{status}:0"))
            self._safe_send(chat_id, f"<b>Фильтры для «{STATUS_LABELS.get(status, status)}»</b>", kb)
            return

        if parts[0] == "qset":
            status, key, val = parts[1], parts[2], int(parts[3])
            flt_map = {"dep": "department_id", "urg": "urgency_id", "cat": "category_id", "asg": "assignee_id"}
            self._show_queue(db, chat_id, tg_id, status, 0, filters={flt_map[key]: val})
            return

        if parts[0] == "fc":
            self._send_fin_card(db, chat_id, tg_id, parts[1])
            return

        if parts[0] == "fa":
            self._handle_fin_action_cb(db, chat_id, tg_id, parts)
            return

        if parts[0] == "done":
            self._handle_complete_cb(db, chat_id, tg_id, parts)
            return

        if parts[0] == "rea" and parts[1] == "u":
            draft = get_draft(db, "telegram", tg_id)
            if not draft or draft.kind != "reassign":
                raise FinError("Черновик переназначения устарел.")
            p = dict(draft.payload_json)
            p["new_assignee_id"] = int(parts[2])
            save_draft(db, "telegram", tg_id, kind="reassign", step="reason", payload=p,
                       chat_id=chat_id, target_request_id=draft.target_request_id, target_version=draft.target_version)
            self._safe_send(chat_id, "Укажите <b>причину смены ответственного</b>:")
            return

        if parts[0] == "adm":
            self._handle_admin_cb(db, chat_id, tg_id, parts, msg_id=msg_id)
            return

    def _handle_create_cb(self, db: Any, chat_id: str, tg_id: str, user: FinUser, parts: list[str]) -> None:
        draft = get_draft(db, "telegram", tg_id)
        if parts[1] == "cancel":
            clear_draft(db, "telegram", tg_id)
            self._safe_send(chat_id, "Черновик заявки отменён.", self._main_menu_markup(user))
            return
        if draft is None or draft.kind != "create":
            raise FinError("Черновик не найден или уже отправлен.")
        p = dict(draft.payload_json or {})

        if parts[1] == "dep":
            raise FinError("Отдел закреплён за вашим профилем и не меняется в форме заявки.")
        elif parts[1] == "cat":
            p["category_id"] = int(parts[2])
            self._advance_create(db, chat_id, tg_id, user, p, "method")
        elif parts[1] == "met":
            p["method_id"] = int(parts[2])
            self._advance_create(db, chat_id, tg_id, user, p, "currency")
        elif parts[1] == "cur":
            p["currency_code"] = parts[2]
            self._advance_create(db, chat_id, tg_id, user, p, "amount")
        elif parts[1] == "urg":
            p["urgency_id"] = int(parts[2])
            self._advance_create(db, chat_id, tg_id, user, p, "requisites")
        elif parts[1] == "edit":
            kb = self._types.InlineKeyboardMarkup(row_width=2)
            for label, fld in [
                ("Категория", "category"), ("Метод", "method"),
                ("Валюта", "currency"), ("Сумма", "amount"), ("Срочность", "urgency"),
                ("Реквизиты", "requisites"), ("Комментарий", "requester_comment"),
            ]:
                kb.add(self._types.InlineKeyboardButton(label, callback_data=f"c:ef:{fld}"))
            self._safe_send(chat_id, "Какое поле изменить?", kb)
        elif parts[1] == "ef":
            fld = parts[2]
            if fld == "department":
                raise FinError("Отдел закреплён за вашим профилем и не меняется в форме заявки.")
            p["_editing_single"] = True
            save_draft(db, "telegram", tg_id, kind="create", step=fld, payload=p, chat_id=chat_id)
            self._prompt_create_step(db, chat_id, fld, p)
        elif parts[1] == "ok":
            draft_v = parts[2]
            idem_key = f"tg:create:{tg_id}:d{draft.id}:v{draft_v}"
            req, created = confirm_request(
                db, platform="telegram", external_user_id=tg_id, chat_id=chat_id,
                payload=p, idempotency_key=idem_key,
            )
            msg = self._safe_send(chat_id, format_request_card_tg(req, for_fin=False), self._requester_card_markup(req))
            register_card(db, request_id=req.id, platform="telegram", chat_id=chat_id,
                          message_id=str(msg.message_id), card_role="requester", user_id=user.id)
            if not created:
                self._safe_send(chat_id, f"Эта заявка уже была создана ранее: <b>{req.id}</b>.")

    def _handle_edit_cb(self, db: Any, chat_id: str, tg_id: str, user: FinUser, parts: list[str]) -> None:
        if parts[1] == "cancel":
            clear_draft(db, "telegram", tg_id)
            self._safe_send(chat_id, "Редактирование заявки отменено.", self._main_menu_markup(user))
            return
        draft = get_draft(db, "telegram", tg_id)
        if draft is None or draft.kind != "edit":
            raise FinError("Черновик редактирования не найден или устарел. Откройте заявку заново.")
        req = get_request(db, draft.target_request_id or "")
        if req is None or req.requester_user_id != user.id:
            clear_draft(db, "telegram", tg_id)
            raise FinError("Заявка не найдена.")
        p = dict(draft.payload_json or {})

        if parts[1] == "back":
            new_draft = save_draft(
                db, "telegram", tg_id, kind="edit", step="menu",
                payload=p, chat_id=chat_id,
                target_request_id=draft.target_request_id, target_version=draft.target_version,
            )
            self._show_edit_menu(chat_id, req, p, new_draft.version)
            return
        if parts[1] == "f":
            fld = parts[2]
            if fld == "department":
                raise FinError("Отдел закреплён за вашим профилем и не меняется.")
            save_draft(
                db, "telegram", tg_id, kind="edit", step=fld,
                payload=p, chat_id=chat_id,
                target_request_id=draft.target_request_id, target_version=draft.target_version,
            )
            self._prompt_edit_field(db, chat_id, fld, p)
            return
        if parts[1] == "cat":
            cat = db.get(FinExpenseCategory, int(parts[2]))
            if cat is None or not cat.is_active:
                raise ValidationError("Выбранная категория расхода недоступна.")
            p["category_id"] = cat.id
            p["category_name"] = cat.name
        elif parts[1] == "met":
            met = db.get(FinPaymentMethod, int(parts[2]))
            if met is None or not met.is_active:
                raise ValidationError("Выбранный метод оплаты недоступен.")
            p["method_id"] = met.id
            p["method_name"] = met.name
        elif parts[1] == "cur":
            cur_code = parts[2].strip().upper()
            cur = next((c for c in list_currencies(db) if c.code == cur_code), None)
            if cur is None:
                raise ValidationError("Выбранная валюта недоступна.")
            p["currency_code"] = cur.code
            try:
                parse_amount(p.get("amount_str") or "", cur.decimals)
            except ValidationError:
                save_draft(
                    db, "telegram", tg_id, kind="edit", step="amount",
                    payload=p, chat_id=chat_id,
                    target_request_id=draft.target_request_id, target_version=draft.target_version,
                )
                self._safe_send(
                    chat_id,
                    f"Валюта изменена на <b>{cur.code}</b> (знаков после запятой: {cur.decimals}).\n"
                    f"Введите корректную <b>сумму</b> в {cur.code}:",
                )
                return
        elif parts[1] == "urg":
            urg = db.get(FinUrgency, int(parts[2]))
            if urg is None or not urg.is_active:
                raise ValidationError("Выбранная срочность недоступна.")
            p["urgency_id"] = urg.id
            p["urgency_name"] = urg.name
        elif parts[1] == "save":
            updated, changes = edit_request(
                db,
                platform="telegram",
                external_user_id=tg_id,
                request_id=draft.target_request_id or "",
                payload=p,
                expected_version=draft.target_version,
            )
            clear_draft(db, "telegram", tg_id)
            if not changes:
                self._safe_send(chat_id, f"Заявка <b>{updated.id}</b> не изменилась.", self._main_menu_markup(user))
                return
            diff_lines = format_edit_changes_html_lines(changes)
            lines = [
                f"✅ Заявка <b>{html.escape(updated.id)}</b> обновлена.",
                "Финсотрудники уведомлены, таблица будет обновлена.",
            ]
            if diff_lines:
                lines.append("")
                lines.extend(f"• {line}" for line in diff_lines)
            self._safe_send(chat_id, "\n".join(lines), self._main_menu_markup(user))
            return
        else:
            return

        new_draft = save_draft(
            db, "telegram", tg_id, kind="edit", step="menu",
            payload=p, chat_id=chat_id,
            target_request_id=draft.target_request_id, target_version=draft.target_version,
        )
        self._show_edit_menu(chat_id, req, p, new_draft.version)

    def _handle_fin_action_cb(self, db: Any, chat_id: str, tg_id: str, parts: list[str]) -> None:
        actor = require_fin_handler(db, "telegram", tg_id)
        action = parts[1]
        req_id = parts[2]
        ver = int(parts[3]) if len(parts) > 3 else None

        if action == "hist":
            entries = get_audit_history(db, req_id)
            self._safe_send(chat_id, format_audit_history_tg(req_id, entries))
            return
        if action == "take":
            req = take_in_work(db, platform="telegram", external_user_id=tg_id, request_id=req_id, expected_version=ver)
            self._safe_send(chat_id, f"Вы взяли заявку <b>{req.id}</b> в работу.")
            return
        if action == "res":
            req = resume_request(db, platform="telegram", external_user_id=tg_id, request_id=req_id, expected_version=ver)
            self._safe_send(chat_id, f"Заявка <b>{req.id}</b> возобновлена и назначена вам.")
            return
        if action == "post":
            save_draft(db, "telegram", tg_id, kind="postpone", step="reason", payload={},
                       chat_id=chat_id, target_request_id=req_id, target_version=ver)
            self._safe_send(chat_id, f"Отложение заявки <b>{req_id}</b>.\nУкажите <b>причину отложения</b>:")
            return
        if action == "ret":
            save_draft(db, "telegram", tg_id, kind="return_queue", step="reason", payload={},
                       chat_id=chat_id, target_request_id=req_id, target_version=ver)
            self._safe_send(chat_id, f"Возврат заявки <b>{req_id}</b> в очередь.\nУкажите <b>причину</b>:")
            return
        if action == "can":
            save_draft(db, "telegram", tg_id, kind="cancel", step="reason", payload={},
                       chat_id=chat_id, target_request_id=req_id, target_version=ver)
            self._safe_send(chat_id, f"Отмена заявки <b>{req_id}</b>.\nУкажите обязательную <b>причину отмены</b>:")
            return
        if action == "rea":
            workers = [w for w in get_request_recipients(db) if w.id != actor.id]
            if not workers:
                raise FinError("Нет других активных финсотрудников, включённых в получение заявок.")
            save_draft(db, "telegram", tg_id, kind="reassign", step="pick", payload={},
                       chat_id=chat_id, target_request_id=req_id, target_version=ver)
            kb = self._types.InlineKeyboardMarkup(row_width=1)
            for w in workers:
                kb.add(self._types.InlineKeyboardButton(w.full_name, callback_data=f"rea:u:{w.id}"))
            self._safe_send(chat_id, f"Кому переназначить заявку <b>{req_id}</b>?", kb)
            return
        if action == "done":
            req = get_request(db, req_id)
            if req is None:
                raise FinError("Заявка не найдена.")
            if req.status != STATUS_IN_PROGRESS:
                raise FinError("Сначала возьмите заявку в работу.")
            save_draft(db, "telegram", tg_id, kind="complete", step="actual_currency",
                       payload={"actual_currency_code": req.currency_code},
                       chat_id=chat_id, target_request_id=req.id, target_version=ver)
            kb = self._types.InlineKeyboardMarkup(row_width=2)
            for c in list_currencies(db):
                mark = "✓ " if c.code == req.currency_code else ""
                kb.add(self._types.InlineKeyboardButton(f"{mark}{c.code}", callback_data=f"done:cur:{c.code}"))
            self._safe_send(
                chat_id,
                f"<b>Закрытие заявки {req.id}</b>\nЗапрошено: {req.amount_str} {req.currency_code}\n\n"
                "Шаг 1/4 — Выберите <b>фактическую валюту оплаты</b> (по умолчанию — валюта заявки):",
                kb,
            )

    def _handle_complete_cb(self, db: Any, chat_id: str, tg_id: str, parts: list[str]) -> None:
        require_fin_handler(db, "telegram", tg_id)
        if parts[1] == "cancel":
            clear_draft(db, "telegram", tg_id)
            self._safe_send(chat_id, "Закрытие заявки отменено.")
            return
        draft = get_draft(db, "telegram", tg_id)
        if not draft or draft.kind != "complete":
            raise FinError("Черновик закрытия не найден.")
        req = get_request(db, draft.target_request_id or "")
        if req is None:
            raise FinError("Заявка не найдена.")
        p = dict(draft.payload_json or {})

        if parts[1] == "cur":
            p["actual_currency_code"] = parts[2]
            save_draft(db, "telegram", tg_id, kind="complete", step="fact_amount",
                       payload=p, chat_id=chat_id, target_request_id=req.id, target_version=draft.target_version)
            self._safe_send(chat_id, f"Шаг 2/4 — Введите <b>фактическую сумму (fact_summ)</b> в {parts[2]}:")
        elif parts[1] == "edit":
            save_draft(db, "telegram", tg_id, kind="complete", step="fact_amount",
                       payload=p, chat_id=chat_id, target_request_id=req.id, target_version=draft.target_version)
            self._safe_send(chat_id, f"Введите новую <b>фактическую сумму</b> ({p.get('actual_currency_code', req.currency_code)}):")
        elif parts[1] in ("ok", "dup"):
            confirm_dup = parts[1] == "dup"
            try:
                closed = complete_request(
                    db, platform="telegram", external_user_id=tg_id,
                    request_id=req.id, payload=p,
                    confirm_duplicate_hash=confirm_dup,
                    expected_version=draft.target_version,
                )
            except DuplicateHashError as exc:
                self._safe_send(
                    chat_id,
                    f"⚠️ {exc}",
                    self._preview_markup("done", draft.version, show_dup_confirm=True),
                )
                return
            clear_draft(db, "telegram", tg_id)
            self._safe_send(
                chat_id,
                f"✅ Заявка <b>{closed.id}</b> закрыта.\nОтбивка заявителю отправляется в исходный канал.",
            )

    def _handle_admin_cb(self, db: Any, chat_id: str, tg_id: str, parts: list[str], *, msg_id: int | None = None) -> None:
        require_admin(db, "telegram", tg_id)
        if parts[1] == "home":
            clear_draft(db, "telegram", tg_id)
            self._show_admin_home(db, chat_id, tg_id)
            return

        if parts[1] == "route":
            if len(parts) >= 4 and parts[2] == "tog":
                admin_toggle_worker_routing(db, "telegram", tg_id, int(parts[3]))
                self._show_worker_routing(db, chat_id, tg_id, edit_message_id=msg_id)
                return
            self._show_worker_routing(db, chat_id, tg_id)
            return

        if parts[1] == "newm" and parts[2] == "h":
            draft = get_draft(db, "telegram", tg_id)
            if draft and draft.step == "add_met_hash":
                admin_create_method(db, "telegram", tg_id, draft.payload_json["name"], requires_hash=(parts[3] == "1"))
                clear_draft(db, "telegram", tg_id)
                self._show_admin_list(db, chat_id, tg_id, "met")
            return

        if parts[1] == "newg" and parts[2] == "u":
            draft = get_draft(db, "telegram", tg_id)
            if draft and draft.step == "add_urg_flag":
                admin_create_urgency(db, "telegram", tg_id, draft.payload_json["name"], draft.payload_json["priority"], is_urgent=(parts[3] == "1"))
                clear_draft(db, "telegram", tg_id)
                self._show_admin_list(db, chat_id, tg_id, "urg")
            return

        if parts[1] == "newu":
            draft = get_draft(db, "telegram", tg_id)
            if not draft or draft.kind != "admin":
                raise FinError("Черновик добавления пользователя устарел.")
            p = dict(draft.payload_json)
            if parts[2] == "r":
                if parts[3] != "requester":
                    raise FinError("В боте можно добавить только заявителя. Финсотрудники, CFO и админы задаются в fin_requests/privileged_users.py.")
                p["role"] = "requester"
                save_draft(db, "telegram", tg_id, kind="admin", step="add_usr_dept", payload=p, chat_id=chat_id)
                self._prompt_new_user_department(db, chat_id)
            elif parts[2] == "d":
                dep_id = None if parts[3] == "0" else int(parts[3])
                admin_create_user(
                    db, "telegram", tg_id,
                    full_name=p["full_name"], role="requester",
                    tg_user_id=p.get("tg_user_id"), slack_user_id=p.get("slack_user_id"),
                    department_id=dep_id, buyer_tag=p.get("buyer_tag", ""),
                )
                clear_draft(db, "telegram", tg_id)
                self._show_admin_list(db, chat_id, tg_id, "usr")
            return

        sec = parts[1]
        if len(parts) == 2:
            self._show_admin_list(db, chat_id, tg_id, sec)
            return

        sub = parts[2]
        if sub == "add":
            prompts = {
                "dep": ("add_dep", "Введите название нового <b>отдела</b>:"),
                "cat": ("add_cat", "Введите название новой <b>категории расхода</b>:"),
                "met": ("add_met_name", "Введите название нового <b>метода оплаты</b>:"),
                "cur": ("add_cur_code", "Введите код новой <b>валюты</b> (например: BTC, GBP, USDT):"),
                "urg": ("add_urg_name", "Введите название нового <b>уровня срочности</b>:"),
                "usr": ("add_usr_name", "Введите <b>ФИО</b> нового пользователя:"),
            }
            step, prompt = prompts[sec]
            save_draft(db, "telegram", tg_id, kind="admin", step=step, payload={}, chat_id=chat_id)
            self._safe_send(chat_id, prompt)
            return

        item_id = int(parts[3])
        if sub == "v":
            self._show_admin_item(db, chat_id, tg_id, sec, item_id)
        elif sub == "tog":
            if sec == "dep":
                item = db.get(FinDepartment, item_id)
                admin_update_department(db, "telegram", tg_id, item_id, is_active=not item.is_active)
            elif sec == "cat":
                item = db.get(FinExpenseCategory, item_id)
                admin_update_category(db, "telegram", tg_id, item_id, is_active=not item.is_active)
            elif sec == "met":
                item = db.get(FinPaymentMethod, item_id)
                admin_update_method(db, "telegram", tg_id, item_id, is_active=not item.is_active)
            elif sec == "cur":
                item = db.get(FinCurrency, item_id)
                admin_update_currency(db, "telegram", tg_id, item_id, is_active=not item.is_active)
            elif sec == "urg":
                item = db.get(FinUrgency, item_id)
                admin_update_urgency(db, "telegram", tg_id, item_id, is_active=not item.is_active)
            self._show_admin_item(db, chat_id, tg_id, sec, item_id)
        elif sub == "ren":
            save_draft(db, "telegram", tg_id, kind="admin", step=f"ren_{sec}", payload={"id": item_id}, chat_id=chat_id)
            self._safe_send(chat_id, "Введите новое название:")
        elif sec == "met" and sub == "hash":
            item = db.get(FinPaymentMethod, item_id)
            admin_update_method(db, "telegram", tg_id, item_id, requires_hash=not item.requires_hash)
            self._show_admin_item(db, chat_id, tg_id, "met", item_id)
        elif sec == "cur" and sub == "dec":
            save_draft(db, "telegram", tg_id, kind="admin", step="edit_cur_dec", payload={"id": item_id}, chat_id=chat_id)
            self._safe_send(chat_id, "Введите количество знаков после запятой (0–8):")
        elif sec == "urg" and sub == "pri":
            save_draft(db, "telegram", tg_id, kind="admin", step="pri_urg", payload={"id": item_id}, chat_id=chat_id)
            self._safe_send(chat_id, "Введите новый числовой приоритет:")
        elif sec == "urg" and sub == "flg":
            item = db.get(FinUrgency, item_id)
            admin_update_urgency(db, "telegram", tg_id, item_id, is_urgent=not item.is_urgent)
            self._show_admin_item(db, chat_id, tg_id, "urg", item_id)
        elif sec == "dep" and sub == "del":
            item = db.get(FinDepartment, item_id)
            if not item:
                raise FinError("Отдел не найден.")
            kb = self._types.InlineKeyboardMarkup(row_width=2)
            kb.row(
                self._types.InlineKeyboardButton("✅ Да, удалить", callback_data=f"adm:dep:delok:{item.id}"),
                self._types.InlineKeyboardButton("❌ Отмена", callback_data=f"adm:dep:v:{item.id}"),
            )
            self._safe_send(
                chat_id,
                f"🗑 <b>Удалить отдел?</b>\n\n"
                f"<b>{html.escape(item.name)}</b>\n\n"
                "Пользователи этого отдела будут откреплены. "
                "В истории заявок сохранится название отдела.",
                kb,
            )
        elif sec == "dep" and sub == "delok":
            deleted = admin_delete_department(db, "telegram", tg_id, item_id)
            self._safe_send(chat_id, f"✅ Отдел «{html.escape(str(deleted['name']))}» удалён.")
            self._show_admin_list(db, chat_id, tg_id, "dep")
        elif sec == "usr" and sub == "del":
            item = db.get(FinUser, item_id)
            if not item:
                raise FinError("Пользователь не найден.")
            if is_locked_privileged_user(item):
                raise FinError(
                    "Пользователи с ролями admin, cfo и fin_worker задаются в fin_requests/privileged_users.py "
                    "и не могут быть удалены через бота."
                )
            kb = self._types.InlineKeyboardMarkup(row_width=2)
            kb.row(
                self._types.InlineKeyboardButton("✅ Да, удалить навсегда", callback_data=f"adm:usr:delok:{item.id}"),
                self._types.InlineKeyboardButton("❌ Отмена", callback_data=f"adm:usr:v:{item.id}"),
            )
            self._safe_send(
                chat_id,
                f"🗑 <b>Удалить пользователя навсегда?</b>\n\n"
                f"<b>{html.escape(item.full_name)}</b>\n"
                f"TG ID: <code>{item.tg_user_id or '—'}</code>\n"
                f"Slack ID: <code>{item.slack_user_id or '—'}</code>\n\n"
                "Запись будет полностью удалена из allowlist.",
                kb,
            )
        elif sec == "usr" and sub == "delok":
            deleted = admin_delete_user(db, "telegram", tg_id, item_id)
            self._safe_send(chat_id, f"✅ Пользователь «{html.escape(str(deleted['full_name']))}» полностью удалён.")
            self._show_admin_list(db, chat_id, tg_id, "usr")
        elif sec == "usr" and sub == "f":
            item = db.get(FinUser, item_id)
            fld = parts[4]
            if item and is_locked_privileged_user(item) and fld != "dept":
                raise FinError(
                    "Пользователи с ролями admin, cfo и fin_worker задаются в fin_requests/privileged_users.py "
                    "и не могут быть изменены, заблокированы или удалены через бота (кроме отдела)."
                )
            if fld == "tog":
                admin_update_user(db, "telegram", tg_id, item_id, is_active=not item.is_active)
                self._show_admin_item(db, chat_id, tg_id, "usr", item_id)
            elif fld == "role":
                raise FinError("Роль пользователя нельзя изменить в боте.")
            elif fld == "dept":
                kb = self._types.InlineKeyboardMarkup(row_width=1)
                if item and item.role == "requester":
                    depts = list_departments_for_requester(db, active_only=False)
                    dept_prompt = "Выберите отдел заявителя (финансовый отдел недоступен):"
                else:
                    depts = list_departments(db, active_only=False)
                    dept_prompt = "Выберите отдел:"
                for d in depts:
                    kb.add(self._types.InlineKeyboardButton(d.name, callback_data=f"adm:usr:d:{item_id}:{d.id}"))
                kb.add(self._types.InlineKeyboardButton("Снять отдел", callback_data=f"adm:usr:d:{item_id}:0"))
                self._safe_send(chat_id, dept_prompt, kb)
            else:
                labels = {"name": "ФИО", "tag": "тэг баера (- для очистки)", "tg": "Telegram user_id (- для очистки)", "sl": "Slack user_id (- для очистки)"}
                save_draft(db, "telegram", tg_id, kind="admin", step="edit_usr_field", payload={"id": item_id, "field": fld}, chat_id=chat_id)
                self._safe_send(chat_id, f"Введите новое значение ({labels.get(fld, fld)}):")
        elif sec == "usr" and sub == "r":
            raise FinError("Роль пользователя нельзя изменить в боте.")
        elif sec == "usr" and sub == "d":
            dep_val = int(parts[4])
            if dep_val == 0:
                admin_update_user(db, "telegram", tg_id, item_id, clear_department=True)
            else:
                admin_update_user(db, "telegram", tg_id, item_id, department_id=dep_val)
            self._show_admin_item(db, chat_id, tg_id, "usr", item_id)


def _extract_file_ref(message: Any) -> str:
    if getattr(message, "document", None):
        return f"tg_doc:{message.document.file_id}"
    if getattr(message, "photo", None):
        return f"tg_photo:{message.photo[-1].file_id}"
    if getattr(message, "video", None):
        return f"tg_video:{message.video.file_id}"
    if getattr(message, "voice", None):
        return f"tg_voice:{message.voice.file_id}"
    if getattr(message, "audio", None):
        return f"tg_audio:{message.audio.file_id}"
    if getattr(message, "sticker", None):
        return f"tg_sticker:{message.sticker.file_id}"
    return "tg_attachment"
