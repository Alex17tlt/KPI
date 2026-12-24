"""Russian card, preview, notification, and audit renderers (TG HTML & Slack mrkdwn)."""
from __future__ import annotations

import html
from urllib.parse import quote

from fin_requests.config import settings
from fin_requests.models import (
    STATUS_CANCELED,
    STATUS_COMPLETED,
    STATUS_IN_PROGRESS,
    STATUS_LABELS,
    STATUS_POSTPONED,
    STATUS_QUEUED,
    FinAuditLog,
    FinRequest,
)
from fin_requests.validation import format_date_ru, format_local_dt


def slack_dm_url(req: FinRequest) -> str | None:
    """Return an HTTPS Slack redirect URL opening a DM with the requester in desktop/web Slack."""
    if req.source_platform != "slack" or not req.source_user_id:
        return None
    params = f"channel={quote(str(req.source_user_id).strip(), safe='')}"
    team_id = (settings.slack_team_id or "").strip()
    if team_id:
        params += f"&team={quote(team_id, safe='')}"
    return f"https://slack.com/app_redirect?{params}"


def _esc_tg(value: object) -> str:
    return html.escape(str(value or ""))


def _esc_slack(value: object) -> str:
    return (
        str(value or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def status_badge(status: str) -> str:
    icons = {
        "QUEUED": "🟡",
        "IN_PROGRESS": "🔵",
        "POSTPONED": "⏸",
        "COMPLETED": "✅",
        "CANCELED": "⛔",
    }
    return f"{icons.get(status, '•')} {STATUS_LABELS.get(status, status)}"


def format_draft_preview_tg(payload: dict) -> str:
    buyer_line = f"<b>Тэг баера:</b> {_esc_tg(payload['buyer_tag'])}\n" if payload.get("buyer_tag") else ""
    return (
        "<b>Проверьте заявку перед отправкой</b>\n\n"
        f"<b>ФИО:</b> {_esc_tg(payload.get('requester_name'))}\n"
        f"{buyer_line}"
        f"<b>Отдел:</b> {_esc_tg(payload.get('department_name'))}\n"
        f"<b>Категория расхода:</b> {_esc_tg(payload.get('category_name'))}\n"
        f"<b>Метод:</b> {_esc_tg(payload.get('method_name'))}\n"
        f"<b>Сумма:</b> {_esc_tg(payload.get('amount_str'))} {_esc_tg(payload.get('currency_code'))}\n"
        f"<b>Срочность:</b> {_esc_tg(payload.get('urgency_name'))}\n"
        f"<b>Реквизиты:</b> <code>{_esc_tg(payload.get('requisites'))}</code>\n"
        f"<b>Комментарий:</b> {_esc_tg(payload.get('requester_comment'))}\n\n"
        "После подтверждения заявка получит ID и попадёт в очередь. Черновики в таблицу не выгружаются."
    )


def format_draft_preview_slack(payload: dict) -> str:
    lines = [
        "*Проверьте заявку перед отправкой*",
        "",
        f"*ФИО:* {_esc_slack(payload.get('requester_name'))}",
    ]
    if payload.get("buyer_tag"):
        lines.append(f"*Тэг баера:* {_esc_slack(payload['buyer_tag'])}")
    lines.extend([
        f"*Отдел:* {_esc_slack(payload.get('department_name'))}",
        f"*Категория расхода:* {_esc_slack(payload.get('category_name'))}",
        f"*Метод:* {_esc_slack(payload.get('method_name'))}",
        f"*Сумма:* {_esc_slack(payload.get('amount_str'))} {_esc_slack(payload.get('currency_code'))}",
        f"*Срочность:* {_esc_slack(payload.get('urgency_name'))}",
        f"*Реквизиты:* `{_esc_slack(payload.get('requisites'))}`",
        f"*Комментарий:* {_esc_slack(payload.get('requester_comment'))}",
    ])
    return "\n".join(lines)


def format_completion_preview_tg(req: FinRequest, payload: dict) -> str:
    lines = [
        f"<b>Проверьте закрытие заявки {_esc_tg(req.id)}</b>",
        "",
        f"<b>Запрошено:</b> {_esc_tg(req.amount_str)} {_esc_tg(req.currency_code)}",
        f"<b>Факт (fact_summ):</b> {_esc_tg(payload.get('fact_amount_str'))} {_esc_tg(payload.get('actual_currency_code'))}",
    ]
    if payload.get("amount_diff_reason"):
        lines.append(f"<b>Причина расхождения:</b> {_esc_tg(payload['amount_diff_reason'])}")
    lines.append(f"<b>Реквизиты:</b> <code>{_esc_tg(req.requisites)}</code>")
    if payload.get("payment_hash"):
        lines.append(f"<b>HASH / подтверждение:</b> <code>{_esc_tg(payload['payment_hash'])}</code>")
    if payload.get("payment_attachment_ref"):
        lines.append(f"<b>Вложение:</b> {_esc_tg(payload['payment_attachment_ref'])}")
    lines.append(f"<b>Комментарий фина:</b> {_esc_tg(payload.get('completion_comment'))}")
    if payload.get("duplicate_hash_ids"):
        dups = ", ".join(payload["duplicate_hash_ids"])
        lines.append("")
        lines.append(f"<b>⚠️ Внимание:</b> этот HASH уже встречался в заявках: {_esc_tg(dups)}. Проверьте, нет ли повторной оплаты!")
    return "\n".join(lines)


def format_request_card_tg(req: FinRequest, *, for_fin: bool = False) -> str:
    urgent_tag = " 🔥" if req.is_urgent and req.status not in (STATUS_COMPLETED, STATUS_CANCELED) else ""
    lines = [
        f"<b>Заявка {_esc_tg(req.id)}{urgent_tag}</b>",
        f"<b>Статус:</b> {status_badge(req.status)}",
        f"<b>Дата создания:</b> {_esc_tg(format_local_dt(req.created_at))}",
        "",
        f"<b>ФИО:</b> {_esc_tg(req.requester_name)}",
    ]
    if req.buyer_tag:
        lines.append(f"<b>Тэг баера:</b> {_esc_tg(req.buyer_tag)}")
    lines.extend([
        f"<b>Отдел:</b> {_esc_tg(req.department_name)}",
        f"<b>Категория расхода:</b> {_esc_tg(req.category_name)}",
        f"<b>Метод:</b> {_esc_tg(req.method_name)}",
        f"<b>Сумма:</b> {_esc_tg(req.amount_str)} {_esc_tg(req.currency_code)}",
        f"<b>Срочность:</b> {_esc_tg(req.urgency_name)}",
        f"<b>Реквизиты:</b> <code>{_esc_tg(req.requisites)}</code>",
        f"<b>Комментарий заявителя:</b> {_esc_tg(req.requester_comment)}",
    ])
    if req.assignee_name:
        lines.append(f"<b>Ответственный:</b> {_esc_tg(req.assignee_name)}")
    if for_fin:
        if req.source_platform == "telegram":
            lines.append("<b>Источник:</b> Telegram")
        else:
            dm_url = slack_dm_url(req)
            if dm_url:
                lines.append(f'<b>Источник:</b> Slack — <a href="{_esc_tg(dm_url)}">Ссылка на Slack DM</a>')
            else:
                lines.append("<b>Источник:</b> Slack")
    if req.status == STATUS_POSTPONED:
        lines.append("")
        lines.append(f"<b>Отложена до:</b> {_esc_tg(format_date_ru(req.postpone_until))}")
        if req.postpone_reason:
            lines.append(f"<b>Причина отложения:</b> {_esc_tg(req.postpone_reason)}")
    if req.status == STATUS_COMPLETED:
        lines.append("")
        lines.append(f"<b>Факт оплаты:</b> {_esc_tg(req.fact_amount_str)} {_esc_tg(req.actual_currency_code)}")
        if req.amount_diff_reason:
            lines.append(f"<b>Причина расхождения:</b> {_esc_tg(req.amount_diff_reason)}")
        if req.paid_at:
            lines.append(f"<b>Дата оплаты:</b> {_esc_tg(format_local_dt(req.paid_at))}")
        if req.payment_hash:
            lines.append(f"<b>HASH / подтверждение:</b> <code>{_esc_tg(req.payment_hash)}</code>")
        if req.payment_attachment_ref:
            lines.append(f"<b>Вложение:</b> {_esc_tg(req.payment_attachment_ref)}")
        if req.completion_comment:
            lines.append(f"<b>Комментарий фина:</b> {_esc_tg(req.completion_comment)}")
    if req.status == STATUS_CANCELED:
        lines.append("")
        lines.append(f"<b>Причина отмены:</b> {_esc_tg(req.cancel_reason)}")
    return "\n".join(lines)


def format_request_card_slack(req: FinRequest) -> str:
    urgent_tag = " :fire:" if req.is_urgent and req.status not in (STATUS_COMPLETED, STATUS_CANCELED) else ""
    lines = [
        f"*Заявка {_esc_slack(req.id)}{urgent_tag}*",
        f"*Статус:* {status_badge(req.status)}",
        f"*Дата создания:* {_esc_slack(format_local_dt(req.created_at))}",
        "",
        f"*ФИО:* {_esc_slack(req.requester_name)}",
    ]
    if req.buyer_tag:
        lines.append(f"*Тэг баера:* {_esc_slack(req.buyer_tag)}")
    lines.extend([
        f"*Отдел:* {_esc_slack(req.department_name)}",
        f"*Категория расхода:* {_esc_slack(req.category_name)}",
        f"*Метод:* {_esc_slack(req.method_name)}",
        f"*Сумма:* {_esc_slack(req.amount_str)} {_esc_slack(req.currency_code)}",
        f"*Срочность:* {_esc_slack(req.urgency_name)}",
        f"*Реквизиты:* `{_esc_slack(req.requisites)}`",
        f"*Комментарий:* {_esc_slack(req.requester_comment)}",
    ])
    if req.assignee_name:
        lines.append(f"*Ответственный:* {_esc_slack(req.assignee_name)}")
    if req.status == STATUS_POSTPONED:
        lines.append(f"*Отложена до:* {_esc_slack(format_date_ru(req.postpone_until))}")
        if req.postpone_reason:
            lines.append(f"*Причина:* {_esc_slack(req.postpone_reason)}")
    if req.status == STATUS_COMPLETED:
        lines.append("")
        lines.append(f"*Факт оплаты:* {_esc_slack(req.fact_amount_str)} {_esc_slack(req.actual_currency_code)}")
        if req.paid_at:
            lines.append(f"*Дата оплаты:* {_esc_slack(format_local_dt(req.paid_at))}")
        if req.payment_hash:
            lines.append(f"*HASH / подтверждение:* `{_esc_slack(req.payment_hash)}`")
        if req.completion_comment:
            lines.append(f"*Комментарий фина:* {_esc_slack(req.completion_comment)}")
    if req.status == STATUS_CANCELED:
        lines.append("")
        lines.append(f"*Причина отмены:* {_esc_slack(req.cancel_reason)}")
    return "\n".join(lines)


def format_completion_notice_tg(req: FinRequest) -> str:
    lines = [
        f"<b>Заявка {_esc_tg(req.id)} выполнена ✅</b>",
        "",
        f"<b>Статус:</b> Выполнена",
        f"<b>Фактическая сумма:</b> {_esc_tg(req.fact_amount_str)} {_esc_tg(req.actual_currency_code)}",
        f"<b>Дата оплаты:</b> {_esc_tg(format_local_dt(req.paid_at or req.completed_at))}",
    ]
    if req.payment_hash:
        lines.append(f"<b>Подтверждение (HASH/номер):</b> <code>{_esc_tg(req.payment_hash)}</code>")
    if req.payment_attachment_ref:
        lines.append(f"<b>Вложение:</b> {_esc_tg(req.payment_attachment_ref)}")
    if req.completion_comment:
        lines.append(f"<b>Комментарий фина:</b> {_esc_tg(req.completion_comment)}")
    return "\n".join(lines)


def format_completion_notice_slack(req: FinRequest) -> str:
    lines = [
        f"*Заявка {_esc_slack(req.id)} выполнена* :white_check_mark:",
        "",
        f"*Статус:* Выполнена",
        f"*Фактическая сумма:* {_esc_slack(req.fact_amount_str)} {_esc_slack(req.actual_currency_code)}",
        f"*Дата оплаты:* {_esc_slack(format_local_dt(req.paid_at or req.completed_at))}",
    ]
    if req.payment_hash:
        lines.append(f"*Подтверждение (HASH/номер):* `{_esc_slack(req.payment_hash)}`")
    if req.completion_comment:
        lines.append(f"*Комментарий фина:* {_esc_slack(req.completion_comment)}")
    return "\n".join(lines)


def format_alert_no_requisites(title: str, req: FinRequest | None = None, details: str = "") -> str:
    """Private operational alert that intentionally omits payment requisites and secrets."""
    parts = [f"<b>{html.escape(title)}</b>"]
    if req is not None:
        parts.append(
            f"ID: <code>{_esc_tg(req.id)}</code>\n"
            f"Статус: {status_badge(req.status)}\n"
            f"Отдел: {_esc_tg(req.department_name)}\n"
            f"Срочность: {_esc_tg(req.urgency_name)}"
        )
    if details:
        parts.append(_esc_tg(details))
    return "\n\n".join(parts)


EDIT_FIELD_LABELS = {
    "buyer_tag": "Тэг баера",
    "category_name": "Категория расхода",
    "method_name": "Метод",
    "amount": "Сумма",
    "urgency_name": "Срочность",
    "requisites": "Реквизиты",
    "requester_comment": "Комментарий",
}


def format_edit_changes_lines(changes: dict) -> list[str]:
    lines: list[str] = []
    for key, diff in (changes or {}).items():
        label = EDIT_FIELD_LABELS.get(key, key)
        old_val = diff.get("old") or "—"
        new_val = diff.get("new") or "—"
        lines.append(f"{label}: {old_val} → {new_val}")
    return lines


def format_edit_changes_html_lines(changes: dict) -> list[str]:
    lines: list[str] = []
    for key, diff in (changes or {}).items():
        label = _esc_tg(EDIT_FIELD_LABELS.get(key, key))
        old_val = _esc_tg(diff.get("old") or "—")
        new_val = _esc_tg(diff.get("new") or "—")
        if key == "requisites":
            lines.append(f"{label}: <code>{old_val}</code> → <code>{new_val}</code>")
        else:
            lines.append(f"{label}: {old_val} → {new_val}")
    return lines


def format_edit_changes_slack_lines(changes: dict) -> list[str]:
    lines: list[str] = []
    for key, diff in (changes or {}).items():
        label = _esc_slack(EDIT_FIELD_LABELS.get(key, key))
        old_val = _esc_slack(diff.get("old") or "—")
        new_val = _esc_slack(diff.get("new") or "—")
        if key == "requisites":
            lines.append(f"{label}: `{old_val}` → `{new_val}`")
        else:
            lines.append(f"{label}: {old_val} → {new_val}")
    return lines


def format_edit_preview_tg(req: FinRequest, payload: dict) -> str:
    buyer_val = payload.get("buyer_tag") or "—"
    return (
        f"<b>Редактирование заявки {_esc_tg(req.id)}</b>\n"
        f"<b>Статус:</b> {status_badge(req.status)}\n\n"
        f"<b>Отдел:</b> {_esc_tg(req.department_name)} <i>(не меняется)</i>\n"
        f"<b>Тэг баера:</b> {_esc_tg(buyer_val)}\n"
        f"<b>Категория расхода:</b> {_esc_tg(payload.get('category_name'))}\n"
        f"<b>Метод:</b> {_esc_tg(payload.get('method_name'))}\n"
        f"<b>Сумма:</b> {_esc_tg(payload.get('amount_str'))} {_esc_tg(payload.get('currency_code'))}\n"
        f"<b>Срочность:</b> {_esc_tg(payload.get('urgency_name'))}\n"
        f"<b>Реквизиты:</b> <code>{_esc_tg(payload.get('requisites'))}</code>\n"
        f"<b>Комментарий:</b> {_esc_tg(payload.get('requester_comment'))}\n\n"
        "Выберите поле для изменения или нажмите «Сохранить изменения»."
    )


def format_audit_history_tg(request_id: str, entries: list[FinAuditLog]) -> str:
    if not entries:
        return f"<b>История заявки {_esc_tg(request_id)}</b>\n\nЗаписей пока нет."
    lines = [f"<b>История заявки {_esc_tg(request_id)}</b>", ""]
    for row in entries[-20:]:
        when = format_local_dt(row.created_at)
        transition = ""
        if row.from_status or row.to_status:
            src = STATUS_LABELS.get(row.from_status or "", row.from_status or "—")
            dst = STATUS_LABELS.get(row.to_status or "", row.to_status or "—")
            transition = f" ({src} → {dst})"
        line = f"• {when} — <b>{_esc_tg(row.action)}</b>{_esc_tg(transition)} — {_esc_tg(row.actor_name)}"
        if row.reason:
            line += f"\n  <i>Причина:</i> {_esc_tg(row.reason)}"
        if row.action == "edit_request":
            change_lines = format_edit_changes_lines((row.details_json or {}).get("changes") or {})
            if change_lines:
                line += "\n  <i>Изменения:</i> " + "; ".join(_esc_tg(c) for c in change_lines)
        lines.append(line)
    return "\n".join(lines)
