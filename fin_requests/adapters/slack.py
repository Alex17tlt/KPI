"""Slack Socket Mode adapter — STRICTLY requester-only (TZ sections 6 & 8).

Features:
- Verifies `team_id` matches `FIN_SLACK_TEAM_ID` (when configured).
- Rejects any financial/admin action server-side even if a payload is forged.
- Private DM / App Home / slash command (`/fin`) menu: «Новая заявка» & «Мои заявки».
- Multi-step modal form -> preview (private DM) -> «Подтвердить» / «Изменить» / «Отменить».
- Updates requester's private DM card in place when status changes.
- Delivers private completion отбивка / cancel notice in Slack DM.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

from fin_requests.config import settings
from fin_requests.db import SessionLocal
from fin_requests.formatters import (
    _esc_slack,
    format_completion_notice_slack,
    format_draft_preview_slack,
    format_edit_changes_slack_lines,
    format_request_card_slack,
    status_badge,
)
from fin_requests.models import (
    ALL_STATUSES,
    EDITABLE_STATUSES,
    STATUS_IN_PROGRESS,
    STATUS_LABELS,
    STATUS_POSTPONED,
    STATUS_QUEUED,
    TERMINAL_STATUSES,
    FinRequest,
)
from fin_requests.service import (
    ConflictError,
    FinError,
    UnauthorizedError,
    auto_enroll_slack_requester,
    can_requester_edit_request,
    confirm_request,
    edit_request,
    get_cards_for_request,
    get_draft,
    get_request,
    list_categories,
    list_currencies,
    list_departments_for_requester,
    list_methods,
    list_requests_for_requester,
    list_urgencies,
    register_card,
    require_active_user,
    resolve_user,
    save_draft,
    set_own_buyer_tag,
    set_own_department,
    validate_create_payload,
)
from fin_requests.validation import ValidationError, format_date_ru, format_local_dt, utcnow_iso

log = logging.getLogger("fin.slack")

ACTIVE_STATUSES = frozenset(s for s in ALL_STATUSES if s not in TERMINAL_STATUSES)


class SlackFinAdapter:
    def __init__(self) -> None:
        self._app: Any = None
        self._handler: Any = None
        self._client: Any = None
        self._lock = threading.Lock()

    def enabled(self) -> bool:
        return bool(settings.slack_bot_token and settings.slack_app_token)

    def _check_team(self, body: dict[str, Any]) -> bool:
        if not settings.slack_team_id:
            return True
        team = body.get("team") or {}
        team_id = body.get("team_id") or (team.get("id") if isinstance(team, dict) else "")
        if not team_id or str(team_id) != settings.slack_team_id:
            log.warning("Rejected Slack event from missing/unexpected team_id=%s", team_id)
            return False
        return True

    def _ensure_slack_user(self, db: Any, slack_user_id: str):
        uid = str(slack_user_id or "").strip().upper()
        if not uid or uid == "USLACKBOT":
            raise UnauthorizedError("У вас нет доступа к финансовому боту.")
        existing = resolve_user(db, "slack", uid)
        if existing is not None:
            if not existing.is_active:
                raise UnauthorizedError(
                    "У вас нет доступа к финансовому боту. Обратитесь к администратору, чтобы вас добавили в список."
                )
            return existing
        if not settings.slack_team_id:
            log.warning("Slack auto-enrollment skipped for %s: FIN_SLACK_TEAM_ID is not configured.", uid)
            raise UnauthorizedError(
                "Авторегистрация недоступна (не задан FIN_SLACK_TEAM_ID). Обратитесь к администратору."
            )
        if not self._client:
            raise UnauthorizedError("Не удалось проверить профиль Slack. Попробуйте позже.")
        try:
            resp = self._client.users_info(user=uid)
        except Exception as exc:
            log.warning("Slack users.info failed for %s: %s", uid, exc)
            raise UnauthorizedError(
                "Не удалось проверить профиль Slack (проверьте scope users:read). Обратитесь к администратору."
            )
        member = resp.get("user") if isinstance(resp, dict) or hasattr(resp, "get") else None
        if (resp.get("ok") is False) or not isinstance(member, dict):
            log.warning("Slack users.info returned invalid payload for %s", uid)
            raise UnauthorizedError("Не удалось проверить профиль Slack. Обратитесь к администратору.")
        if member.get("deleted"):
            raise UnauthorizedError("Ваш аккаунт Slack деактивирован.")
        if member.get("is_bot") or str(member.get("id") or "").upper() == "USLACKBOT":
            raise UnauthorizedError("Боты не могут использовать финансового бота.")
        if (
            member.get("is_restricted")
            or member.get("is_ultra_restricted")
            or member.get("is_stranger")
        ):
            raise UnauthorizedError("Гостевые и внешние аккаунты Slack не имеют доступа к финансовому боту.")
        member_team_id = str(member.get("team_id") or "")
        if member_team_id and member_team_id != settings.slack_team_id:
            raise UnauthorizedError("Доступ разрешён только сотрудникам рабочего пространства компании.")
        profile = member.get("profile") or {}
        full_name = str(
            profile.get("real_name")
            or member.get("real_name")
            or profile.get("display_name")
            or member.get("name")
            or uid
        ).strip()[:200]
        return auto_enroll_slack_requester(db, uid, full_name=full_name)

    def start(self) -> None:
        if not self.enabled():
            log.info("Slack tokens not configured — Slack adapter disabled.")
            return
        with self._lock:
            if self._handler is not None:
                return
            try:
                from slack_bolt import App
                from slack_bolt.adapter.socket_mode import SocketModeHandler
            except ImportError:
                log.error("slack_bolt is not installed — Slack adapter cannot start.")
                return

            app = App(token=settings.slack_bot_token)
            self._app = app
            self._client = app.client
            self._register_handlers(app)
            self._handler = SocketModeHandler(app, settings.slack_app_token)
            self._handler.connect()
            log.info("Slack Socket Mode listener started (requester-only mode)")

    def stop(self) -> None:
        with self._lock:
            handler = self._handler
            self._handler = None
        if handler is not None:
            try:
                handler.close()
            except Exception:
                log.exception("Failed closing Slack Socket Mode handler")

    # ------------------------------------------------------------------
    # Private DM messaging helpers (used by worker & handlers)
    # ------------------------------------------------------------------

    def _open_dm(self, slack_user_id: str) -> str:
        resp = self._client.conversations_open(users=[slack_user_id])
        return str(resp["channel"]["id"])

    def _send_dm(self, channel_id: str, text: str, blocks: list[dict] | None = None) -> str:
        kwargs: dict[str, Any] = {"channel": channel_id, "text": text[:3000]}
        if blocks:
            kwargs["blocks"] = blocks
        resp = self._client.chat_postMessage(**kwargs)
        return str(resp["ts"])

    def _update_dm(self, channel_id: str, ts: str, text: str, blocks: list[dict] | None = None) -> None:
        kwargs: dict[str, Any] = {"channel": channel_id, "ts": ts, "text": text[:3000]}
        if blocks is not None:
            kwargs["blocks"] = blocks
        self._client.chat_update(**kwargs)

    @staticmethod
    def _is_editable(req: FinRequest) -> bool:
        return req.status in EDITABLE_STATUSES and not req.paid_at

    @classmethod
    def _request_card_blocks(cls, req: FinRequest) -> list[dict[str, Any]]:
        text = format_request_card_slack(req)
        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}
        ]
        if cls._is_editable(req):
            blocks.append(
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "text": {"type": "plain_text", "text": "Изменить заявку"},
                            "action_id": "fin_edit_request",
                            "value": f"{req.id}:{req.version}",
                        }
                    ],
                }
            )
        return blocks

    def refresh_request_cards(self, db: Any, req: FinRequest) -> None:
        if not self._client:
            return
        cards = [c for c in get_cards_for_request(db, req.id) if c.platform == "slack"]
        if cards:
            text = format_request_card_slack(req)
            blocks = self._request_card_blocks(req)
            for card in cards:
                try:
                    self._update_dm(card.chat_id, card.message_id, text, blocks)
                except Exception:
                    log.exception("Failed refreshing Slack card %s/%s for %s", card.chat_id, card.message_id, req.id)
        if req.source_platform == "slack" and req.source_user_id:
            self._publish_home_view(req.source_user_id)

    def notify_requester(self, db: Any, req: FinRequest, event_kind: str, payload: dict[str, Any]) -> None:
        if not self._client:
            raise RuntimeError("Slack client is not connected.")
        channel_id = req.source_chat_id or self._open_dm(req.source_user_id)
        if event_kind == "completed":
            text = format_completion_notice_slack(req)
            self._send_dm(channel_id, text)
            if req.source_platform == "slack" and req.source_user_id:
                self._publish_home_view(req.source_user_id)
            return
        if event_kind == "canceled":
            reason = payload.get("reason") or req.cancel_reason
            text = f"*Заявка {req.id} отменена* :no_entry:\n*Причина:* {reason}"
            self._send_dm(channel_id, text)
            if req.source_platform == "slack" and req.source_user_id:
                self._publish_home_view(req.source_user_id)
            return
        new_status = payload.get("status") or req.status
        req_id_esc = _esc_slack(req.id)
        if new_status == STATUS_IN_PROGRESS:
            header = f":large_blue_circle: *Вашу заявку {req_id_esc} взяли в работу*"
        elif new_status == STATUS_POSTPONED:
            header = f":pause_button: *Вашу заявку {req_id_esc} отложили*"
        elif new_status == STATUS_QUEUED:
            header = f":large_yellow_circle: *Вашу заявку {req_id_esc} вернули в очередь*"
        else:
            st_label = STATUS_LABELS.get(new_status, new_status)
            header = f"*Заявка {req_id_esc}:* {status_badge(new_status)} ({st_label})"
        lines = [header]
        if payload.get("assignee_name"):
            lines.append(f"*Ответственный:* {_esc_slack(payload['assignee_name'])}")
        if payload.get("postpone_until"):
            lines.append(f"*Отложена до:* {format_date_ru(payload['postpone_until'])}")
        if payload.get("reason"):
            lines.append(f"*Причина:* {_esc_slack(payload['reason'])}")
        self._send_dm(channel_id, "\n".join(lines))
        if req.source_platform == "slack" and req.source_user_id:
            self._publish_home_view(req.source_user_id)

    # ------------------------------------------------------------------
    # Handlers (strictly requester-only!)
    # ------------------------------------------------------------------

    def _register_handlers(self, app: Any) -> None:
        @app.command("/fin")
        def cmd_fin(ack, body, client):
            ack()
            if not self._check_team(body):
                return
            user_id = str(body.get("user_id") or "")
            self._send_main_menu(user_id)

        @app.event("app_home_opened")
        def on_app_home_opened(event, body):
            if not self._check_team(body):
                return
            if event.get("tab") != "home":
                return
            user_id = str(event.get("user") or "")
            if not user_id:
                return
            self._publish_home_view(user_id)

        @app.event("message")
        def on_dm_message(event, body):
            if not self._check_team(body):
                return
            if event.get("channel_type") != "im" or event.get("bot_id") or event.get("subtype"):
                return
            user_id = str(event.get("user") or "")
            if not user_id:
                return
            self._send_main_menu(user_id)

        @app.action("fin_new_request")
        def on_new_request(ack, body, client):
            ack()
            if not self._check_team(body):
                return
            user_id = str((body.get("user") or {}).get("id") or "")
            trigger_id = body.get("trigger_id")
            self._open_create_modal(user_id, trigger_id)

        @app.action("fin_my_requests")
        def on_my_requests(ack, body):
            ack()
            if not self._check_team(body):
                return
            user_id = str((body.get("user") or {}).get("id") or "")
            is_home = (body.get("view") or {}).get("type") == "home"
            self._send_my_requests(user_id, from_home=is_home)

        @app.view("fin_create_modal")
        def on_create_modal_submit(ack, body, view):
            if not self._check_team(body):
                ack()
                return
            user_id = str((body.get("user") or {}).get("id") or "")
            values = view.get("state", {}).get("values", {})
            raw_payload = self._extract_modal_values(values)
            try:
                with SessionLocal() as db:
                    user = require_active_user(db, "slack", user_id)
                    initial_dept_id = (
                        int(raw_payload["department_id"])
                        if (not user.department_id and raw_payload.get("department_id"))
                        else None
                    )
                    clean = validate_create_payload(
                        db, user, raw_payload, initial_department_id=initial_dept_id
                    )
                    if initial_dept_id is not None:
                        user = set_own_department(db, "slack", user_id, initial_dept_id)
                    if clean["buyer_tag"] != (user.buyer_tag or ""):
                        user = set_own_buyer_tag(db, "slack", user_id, clean["buyer_tag"])
                    channel_id = self._open_dm(user_id)
                    # Modal submit == final submission: create the request directly
                    # (previously this only saved a draft and required a second
                    # "Подтвердить" click in DM, which users missed).
                    req, created = confirm_request(
                        db,
                        platform="slack",
                        external_user_id=user_id,
                        chat_id=channel_id,
                        payload=clean,
                        idempotency_key=f"slack:modal:{user_id}:{view.get('id')}",
                    )
                    ack()
                    card_text = format_request_card_slack(req)
                    card_blocks = self._request_card_blocks(req)
                    new_ts = self._send_dm(channel_id, card_text, card_blocks)
                    register_card(
                        db,
                        request_id=req.id,
                        platform="slack",
                        chat_id=channel_id,
                        message_id=new_ts,
                        card_role="requester",
                        user_id=req.requester_user_id,
                    )
                self._send_post_submit_menu(channel_id, user_id)
                self._publish_home_view(user_id)
            except ValidationError as exc:
                ack(response_action="errors", errors={"amount_block": str(exc)})
            except FinError as exc:
                ack()
                try:
                    channel_id = self._open_dm(user_id)
                    self._send_dm(channel_id, f":warning: {exc}")
                except Exception:
                    log.exception("Failed sending Slack error DM")

        @app.action("fin_confirm_create")
        def on_confirm_create(ack, body, action):
            ack()
            if not self._check_team(body):
                return
            user_id = str((body.get("user") or {}).get("id") or "")
            draft_v = str(action.get("value") or "1")
            channel_id = str((body.get("channel") or {}).get("id") or "")
            msg_ts = str((body.get("message") or {}).get("ts") or "")
            try:
                with SessionLocal() as db:
                    draft = get_draft(db, "slack", user_id)
                    if draft is None or draft.kind != "create":
                        self._send_dm(channel_id, "Черновик не найден или уже подтверждён. Создайте новую заявку через /fin.")
                        return
                    idem_key = f"slack:create:{user_id}:d{draft.id}:v{draft_v}"
                    req, created = confirm_request(
                        db,
                        platform="slack",
                        external_user_id=user_id,
                        chat_id=channel_id,
                        payload=draft.payload_json,
                        idempotency_key=idem_key,
                    )
                    card_text = format_request_card_slack(req)
                    card_blocks = self._request_card_blocks(req)
                    if msg_ts:
                        self._update_dm(channel_id, msg_ts, card_text, card_blocks)
                        register_card(
                            db,
                            request_id=req.id,
                            platform="slack",
                            chat_id=channel_id,
                            message_id=msg_ts,
                            card_role="requester",
                            user_id=req.requester_user_id,
                        )
                    else:
                        new_ts = self._send_dm(channel_id, card_text, card_blocks)
                        register_card(
                            db,
                            request_id=req.id,
                            platform="slack",
                            chat_id=channel_id,
                            message_id=new_ts,
                            card_role="requester",
                            user_id=req.requester_user_id,
                        )
                    if not created:
                        self._send_dm(channel_id, f"Эта заявка уже была создана ранее: *{req.id}*.")
            except FinError as exc:
                self._send_dm(channel_id, f":warning: {exc}")
                return
            self._send_post_submit_menu(channel_id, user_id)
            self._publish_home_view(user_id)

        @app.action("fin_edit_create")
        def on_edit_create(ack, body):
            ack()
            if not self._check_team(body):
                return
            user_id = str((body.get("user") or {}).get("id") or "")
            trigger_id = body.get("trigger_id")
            with SessionLocal() as db:
                draft = get_draft(db, "slack", user_id)
                prefill = draft.payload_json if draft else None
            self._open_create_modal(user_id, trigger_id, prefill=prefill)

        @app.action("fin_edit_request")
        def on_edit_request(ack, body, action):
            ack()
            if not self._check_team(body):
                return
            user_id = str((body.get("user") or {}).get("id") or "")
            trigger_id = body.get("trigger_id")
            raw_val = str((action or {}).get("value") or "")
            req_id = raw_val.split(":", 1)[0].strip()
            if not req_id:
                return
            self._open_edit_modal(user_id, trigger_id, req_id)

        @app.view("fin_edit_modal")
        def on_edit_modal_submit(ack, body, view):
            if not self._check_team(body):
                ack()
                return
            user_id = str((body.get("user") or {}).get("id") or "")
            meta = str(view.get("private_metadata") or "")
            meta_parts = meta.split(":", 1)
            req_id = meta_parts[0].strip()
            expected_version = int(meta_parts[1]) if len(meta_parts) > 1 and meta_parts[1].isdigit() else None
            values = view.get("state", {}).get("values", {})
            raw_payload = self._extract_modal_values(values)
            try:
                with SessionLocal() as db:
                    req, changes = edit_request(
                        db,
                        platform="slack",
                        external_user_id=user_id,
                        request_id=req_id,
                        payload=raw_payload,
                        expected_version=expected_version,
                    )
                    ack()
                    channel_id = req.source_chat_id or self._open_dm(user_id)
                    if not changes:
                        self._send_dm(channel_id, f"Заявка *{req.id}* не изменилась.")
                        return
                    self.refresh_request_cards(db, req)
                    diff_lines = format_edit_changes_slack_lines(changes)
                    summary = [
                        f"*Заявка {_esc_slack(req.id)} обновлена* :pencil2:",
                        "Финсотрудники уведомлены, таблица будет обновлена.",
                    ]
                    if diff_lines:
                        summary.append("")
                        summary.extend(f"• {line}" for line in diff_lines)
                    self._send_dm(channel_id, "\n".join(summary))
            except ValidationError as exc:
                ack(response_action="errors", errors={self._validation_error_block(str(exc)): str(exc)})
            except FinError as exc:
                ack()
                try:
                    channel_id = self._open_dm(user_id)
                    self._send_dm(channel_id, f":warning: {exc}")
                    self._publish_home_view(user_id)
                except Exception:
                    log.exception("Failed sending Slack edit error DM")

        @app.action("fin_cancel_create")
        def on_cancel_create(ack, body):
            ack()
            if not self._check_team(body):
                return
            user_id = str((body.get("user") or {}).get("id") or "")
            channel_id = str((body.get("channel") or {}).get("id") or "")
            msg_ts = str((body.get("message") or {}).get("ts") or "")
            with SessionLocal() as db:
                from fin_requests.service import clear_draft

                clear_draft(db, "slack", user_id)
            cancel_text = "Черновик заявки отменён."
            if msg_ts:
                self._update_dm(
                    channel_id,
                    msg_ts,
                    cancel_text,
                    [{"type": "section", "text": {"type": "mrkdwn", "text": cancel_text}}],
                )
            else:
                self._send_dm(channel_id, cancel_text)

        # Explicit server-side guard: block any forged financial/admin action IDs in Slack.
        @app.action({"action_id": "fin_admin_action"})
        def on_blocked_admin(ack, body):
            ack()
            user_id = str((body.get("user") or {}).get("id") or "")
            try:
                ch = self._open_dm(user_id)
                self._send_dm(ch, "Финансовые и административные операции доступны только в Telegram-боте.")
            except Exception:
                pass

    @staticmethod
    def _action_buttons_block() -> dict[str, Any]:
        return {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Новая заявка"},
                    "style": "primary",
                    "action_id": "fin_new_request",
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Мои заявки"},
                    "action_id": "fin_my_requests",
                },
            ],
        }

    def _menu_blocks(self, name: str) -> list[dict[str, Any]]:
        return [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"Здравствуйте, *{_esc_slack(name)}*!\n"
                        "Здесь можно подать заявку в финансовый отдел и посмотреть статус своих заявок.\n"
                        "_Обработка заявок выполняется финотделом в Telegram._"
                    ),
                },
            },
            self._action_buttons_block(),
        ]

    @staticmethod
    def _format_request_line(r: FinRequest) -> str:
        parts = [
            f"• *{r.id}* — {status_badge(r.status)} — "
            f"{_esc_slack(r.amount_str)} {_esc_slack(r.currency_code)} "
            f"({_esc_slack(r.category_name)})"
        ]
        if r.assignee_name:
            parts.append(f"— {_esc_slack(r.assignee_name)}")
        if r.status == STATUS_POSTPONED and r.postpone_until:
            parts.append(f"_(до {format_date_ru(r.postpone_until)})_")
        return " ".join(parts)

    @staticmethod
    def _mrkdwn_blocks(lines: list[str], *, limit: int = 2900) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        chunk: list[str] = []
        chunk_len = 0
        for line in lines:
            add_len = len(line) + (1 if chunk else 0)
            if chunk and chunk_len + add_len > limit:
                blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(chunk)}})
                chunk = [line]
                chunk_len = len(line)
            else:
                chunk.append(line)
                chunk_len += add_len
        if chunk:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(chunk)}})
        return blocks

    def _requests_blocks(
        self,
        db: Any,
        slack_user_id: str,
        *,
        include_history: bool = False,
        history_limit: int = 10,
    ) -> list[dict[str, Any]]:
        active = list_requests_for_requester(
            db, "slack", slack_user_id, limit=50, statuses=ACTIVE_STATUSES
        )
        blocks: list[dict[str, Any]] = []
        if active:
            blocks.append(
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "*Заявки в работе / активные сейчас:*"},
                }
            )
            for r in active:
                sec_block: dict[str, Any] = {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": self._format_request_line(r)},
                }
                if self._is_editable(r):
                    sec_block["accessory"] = {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Изменить"},
                        "action_id": "fin_edit_request",
                        "value": f"{r.id}:{r.version}",
                    }
                blocks.append(sec_block)
        else:
            blocks.append(
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "*Заявки в работе / активные сейчас:*\nПока нет активных заявок."},
                }
            )

        if include_history:
            history = list_requests_for_requester(
                db, "slack", slack_user_id, limit=history_limit, statuses=TERMINAL_STATUSES
            )
            if history:
                lines = ["*Последние завершённые / отменённые:*", ""]
                lines.extend(self._format_request_line(r) for r in history)
                blocks.append({"type": "divider"})
                blocks.extend(self._mrkdwn_blocks(lines))
        return blocks

    def _build_home_view(self, slack_user_id: str, *, show_history: bool = False) -> dict[str, Any]:
        try:
            with SessionLocal() as db:
                user = self._ensure_slack_user(db, slack_user_id)
                name = user.full_name
                blocks = [
                    {
                        "type": "header",
                        "text": {"type": "plain_text", "text": "Финансовые заявки"},
                    },
                    *self._menu_blocks(name),
                    {"type": "divider"},
                    *self._requests_blocks(db, slack_user_id, include_history=show_history),
                    {
                        "type": "context",
                        "elements": [
                            {
                                "type": "mrkdwn",
                                "text": f"Обновлено: {format_local_dt(utcnow_iso())}",
                            }
                        ],
                    },
                ]
        except FinError as exc:
            blocks = [
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": f":no_entry: {exc}"},
                }
            ]
        return {"type": "home", "blocks": blocks}

    def _publish_home_view(self, slack_user_id: str, *, show_history: bool = False) -> None:
        if not self._client:
            return
        try:
            view = self._build_home_view(slack_user_id, show_history=show_history)
            self._client.views_publish(user_id=slack_user_id, view=view)
        except Exception:
            log.exception("Failed publishing Slack Home tab for user=%s", slack_user_id)

    def _send_main_menu(self, slack_user_id: str) -> None:
        channel_id = self._open_dm(slack_user_id)
        try:
            with SessionLocal() as db:
                user = self._ensure_slack_user(db, slack_user_id)
                name = user.full_name
        except FinError as exc:
            self._send_dm(channel_id, f":no_entry: {exc}")
            return

        self._send_dm(channel_id, "Меню финансовых заявок", self._menu_blocks(name))

    def _send_post_submit_menu(self, channel_id: str, slack_user_id: str) -> None:
        try:
            with SessionLocal() as db:
                blocks = [
                    *self._requests_blocks(db, slack_user_id, include_history=False),
                    self._action_buttons_block(),
                ]
        except FinError as exc:
            self._send_dm(channel_id, f":no_entry: {exc}")
            return
        self._send_dm(channel_id, "Заявки в работе / Новая заявка", blocks)

    def _send_my_requests(self, slack_user_id: str, *, from_home: bool = False) -> None:
        if from_home:
            self._publish_home_view(slack_user_id, show_history=True)
            return
        channel_id = self._open_dm(slack_user_id)
        try:
            with SessionLocal() as db:
                self._ensure_slack_user(db, slack_user_id)
                req_blocks = self._requests_blocks(db, slack_user_id, include_history=True)
        except FinError as exc:
            self._send_dm(channel_id, f":no_entry: {exc}")
            return
        blocks = [*req_blocks, self._action_buttons_block()]
        self._send_dm(channel_id, "Ваши заявки", blocks)

    def _editable_form_blocks(
        self,
        *,
        cat_opts: list[tuple[str, str]],
        method_opts: list[tuple[str, str]],
        currency_opts: list[tuple[str, str]],
        urgency_opts: list[tuple[str, str]],
        pre: dict[str, Any],
        default_buyer_tag: str,
    ) -> list[dict[str, Any]]:
        initial_buyer_tag = str(pre["buyer_tag"]) if "buyer_tag" in pre else default_buyer_tag
        return [
            _input_block(
                "buyer_tag_block",
                "buyer_tag_input",
                "Тэг баера (если актуально)",
                "Например: IVN (необязательно)",
                initial_buyer_tag,
                optional=True,
            ),
            _select_block("category_block", "category_input", "Категория расхода", cat_opts, str(pre.get("category_id") or "")),
            _select_block("method_block", "method_input", "Метод оплаты", method_opts, str(pre.get("method_id") or "")),
            _input_block("amount_block", "amount_input", "Сумма", "Например: 1500.50", pre.get("amount_str") or ""),
            _select_block("currency_block", "currency_input", "Валюта", currency_opts, pre.get("currency_code") or ""),
            _select_block("urgency_block", "urgency_input", "Срочность", urgency_opts, str(pre.get("urgency_id") or "")),
            _input_block("requisites_block", "requisites_input", "Реквизиты", "Кошелёк / карта / счёт", pre.get("requisites") or "", multiline=True),
            _input_block("comment_block", "comment_input", "Комментарий заявителя", "Назначение платежа (только текст)", pre.get("requester_comment") or "", multiline=True),
        ]

    @staticmethod
    def _validation_error_block(msg: str) -> str:
        low = msg.lower()
        if "категор" in low:
            return "category_block"
        if "метод" in low:
            return "method_block"
        if "валют" in low:
            return "currency_block"
        if "срочност" in low:
            return "urgency_block"
        if "реквизит" in low:
            return "requisites_block"
        if "комментар" in low:
            return "comment_block"
        return "amount_block"

    def _open_edit_modal(
        self, slack_user_id: str, trigger_id: str | None, request_id: str
    ) -> None:
        if not trigger_id:
            return
        with SessionLocal() as db:
            try:
                user = self._ensure_slack_user(db, slack_user_id)
                req = get_request(db, request_id)
                if req is None or req.requester_user_id != user.id:
                    raise FinError("Заявка не найдена.")
                if not can_requester_edit_request(req, user):
                    raise ConflictError(
                        f"Заявку {req.id} нельзя редактировать в статусе "
                        f"«{STATUS_LABELS.get(req.status, req.status)}». "
                        "Доступно только для заявок «В очереди» и «Отложенные»."
                    )
            except FinError as exc:
                ch = self._open_dm(slack_user_id)
                self._send_dm(ch, f":warning: {exc}")
                self._publish_home_view(slack_user_id)
                return

            dept_name = req.department_name
            user_name = user.full_name
            cat_opts = [(str(c.id), c.name) for c in list_categories(db)]
            method_opts = [(str(m.id), m.name) for m in list_methods(db)]
            currency_opts = [
                (c.code, f"{c.code} ({c.name})" if c.name else c.code)
                for c in list_currencies(db)
            ]
            urgency_opts = [(str(u.id), u.name) for u in list_urgencies(db)]
            pre = {
                "buyer_tag": req.buyer_tag or "",
                "category_id": req.category_id,
                "method_id": req.method_id,
                "amount_str": req.amount_str,
                "currency_code": req.currency_code,
                "urgency_id": req.urgency_id,
                "requisites": req.requisites,
                "requester_comment": req.requester_comment,
            }
            req_id_s = req.id
            req_ver = req.version

        if not (cat_opts and method_opts and currency_opts and urgency_opts):
            ch = self._open_dm(slack_user_id)
            self._send_dm(ch, "Справочники ещё не заполнены администратором. Попробуйте позже.")
            return

        blocks: list[dict[str, Any]] = [
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": f"Заявка: *{req_id_s}*  |  ФИО: *{user_name}*  |  Отдел: *{dept_name}* _(не меняется)_",
                    }
                ],
            },
            *self._editable_form_blocks(
                cat_opts=cat_opts,
                method_opts=method_opts,
                currency_opts=currency_opts,
                urgency_opts=urgency_opts,
                pre=pre,
                default_buyer_tag=pre["buyer_tag"],
            ),
        ]

        self._client.views_open(
            trigger_id=trigger_id,
            view={
                "type": "modal",
                "callback_id": "fin_edit_modal",
                "private_metadata": f"{req_id_s}:{req_ver}",
                "title": {"type": "plain_text", "text": "Изменить заявку"},
                "submit": {"type": "plain_text", "text": "Сохранить"},
                "close": {"type": "plain_text", "text": "Отмена"},
                "blocks": blocks,
            },
        )

    def _open_create_modal(
        self, slack_user_id: str, trigger_id: str | None, prefill: dict[str, Any] | None = None
    ) -> None:
        if not trigger_id:
            return
        with SessionLocal() as db:
            try:
                user = self._ensure_slack_user(db, slack_user_id)
            except FinError as exc:
                ch = self._open_dm(slack_user_id)
                self._send_dm(ch, f":no_entry: {exc}")
                return
            user_name = user.full_name
            user_buyer_tag = user.buyer_tag or ""
            user_dept_id = user.department_id
            user_dept_name = user.department.name if user.department else ""
            dept_opts = [(str(d.id), d.name) for d in list_departments_for_requester(db)]
            cat_opts = [(str(c.id), c.name) for c in list_categories(db)]
            method_opts = [(str(m.id), m.name) for m in list_methods(db)]
            currency_opts = [
                (c.code, f"{c.code} ({c.name})" if c.name else c.code)
                for c in list_currencies(db)
            ]
            urgency_opts = [(str(u.id), u.name) for u in list_urgencies(db)]

        if not (cat_opts and method_opts and currency_opts and urgency_opts) or (
            not user_dept_id and not dept_opts
        ):
            ch = self._open_dm(slack_user_id)
            self._send_dm(ch, "Справочники ещё не заполнены администратором. Попробуйте позже.")
            return

        pre = prefill or {}
        blocks: list[dict[str, Any]] = [
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": f"ФИО: *{user_name}*"}],
            }
        ]
        if not user_dept_id:
            blocks.append(
                _select_block("department_block", "department_input", "Отдел", dept_opts, str(pre.get("department_id") or ""))
            )
        else:
            blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"Отдел: *{user_dept_name}*"}]})

        blocks.extend(
            self._editable_form_blocks(
                cat_opts=cat_opts,
                method_opts=method_opts,
                currency_opts=currency_opts,
                urgency_opts=urgency_opts,
                pre=pre,
                default_buyer_tag=user_buyer_tag,
            )
        )

        self._client.views_open(
            trigger_id=trigger_id,
            view={
                "type": "modal",
                "callback_id": "fin_create_modal",
                "title": {"type": "plain_text", "text": "Новая заявка"},
                "submit": {"type": "plain_text", "text": "Отправить"},
                "close": {"type": "plain_text", "text": "Отмена"},
                "blocks": blocks,
            },
        )

    def _send_preview_dm(self, channel_id: str, payload: dict[str, Any], draft_version: int) -> None:
        text = format_draft_preview_slack(payload)
        blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}},
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Подтвердить"},
                        "style": "primary",
                        "action_id": "fin_confirm_create",
                        "value": str(draft_version),
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Изменить"},
                        "action_id": "fin_edit_create",
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Отменить"},
                        "style": "danger",
                        "action_id": "fin_cancel_create",
                    },
                ],
            },
        ]
        self._send_dm(channel_id, text, blocks)

    @staticmethod
    def _extract_modal_values(values: dict[str, Any]) -> dict[str, Any]:
        def _sel(block: str, action: str) -> str | None:
            opt = ((values.get(block) or {}).get(action) or {}).get("selected_option")
            return str(opt["value"]) if opt and opt.get("value") is not None else None

        def _txt(block: str, action: str) -> str:
            return str(((values.get(block) or {}).get(action) or {}).get("value") or "")

        out: dict[str, Any] = {
            "buyer_tag": _txt("buyer_tag_block", "buyer_tag_input").strip(),
            "category_id": _sel("category_block", "category_input"),
            "method_id": _sel("method_block", "method_input"),
            "amount_raw": _txt("amount_block", "amount_input"),
            "currency_code": _sel("currency_block", "currency_input"),
            "urgency_id": _sel("urgency_block", "urgency_input"),
            "requisites": _txt("requisites_block", "requisites_input"),
            "requester_comment": _txt("comment_block", "comment_input"),
        }
        dep = _sel("department_block", "department_input")
        if dep:
            out["department_id"] = dep
        return out


def _select_block(
    block_id: str,
    action_id: str,
    label: str,
    options: list[tuple[str, str]],
    initial_value: str = "",
) -> dict[str, Any]:
    opts = [
        {"text": {"type": "plain_text", "text": text[:75]}, "value": val}
        for val, text in options[:100]
    ]
    element: dict[str, Any] = {
        "type": "static_select",
        "action_id": action_id,
        "placeholder": {"type": "plain_text", "text": "Выберите..."},
        "options": opts,
    }
    if initial_value:
        for opt in opts:
            if opt["value"] == initial_value:
                element["initial_option"] = opt
                break
    return {
        "type": "input",
        "block_id": block_id,
        "label": {"type": "plain_text", "text": label},
        "element": element,
    }


def _input_block(
    block_id: str,
    action_id: str,
    label: str,
    placeholder: str,
    initial_value: str = "",
    *,
    multiline: bool = False,
    optional: bool = False,
) -> dict[str, Any]:
    element: dict[str, Any] = {
        "type": "plain_text_input",
        "action_id": action_id,
        "multiline": multiline,
        "placeholder": {"type": "plain_text", "text": placeholder},
    }
    if initial_value:
        element["initial_value"] = initial_value
    block: dict[str, Any] = {
        "type": "input",
        "block_id": block_id,
        "label": {"type": "plain_text", "text": label},
        "element": element,
    }
    if optional:
        block["optional"] = True
    return block
