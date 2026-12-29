"""Declarative field definitions, validation, and formatting for department requests.

Single source of truth shared by the Telegram bot wizard and the KPI web UI.
Editing labels, choices, or validation here requires no DB schema migration.
"""
from __future__ import annotations

import html
import math
import re
from typing import Any

CONSUMABLE_TYPES: list[tuple[str, str]] = [
    ("avtik", "Автик"),
    ("log", "лог"),
    ("bm3", "БМ+3"),
]
LEGACY_CONSUMABLE_TYPES: list[tuple[str, str]] = [
    ("logs", "Логи"),
    ("autoregs", "Автореги"),
]
CONSUMABLE_LABELS: dict[str, str] = dict(CONSUMABLE_TYPES + LEGACY_CONSUMABLE_TYPES)

PRIORITIES: list[tuple[str, str]] = [
    ("normal", "Обычный"),
    ("urgent", "Срочный"),
]
PRIORITY_LABELS: dict[str, str] = dict(PRIORITIES)

STATUS_ORDER: list[tuple[str, str]] = [
    ("new", "Новая"),
    ("in_progress", "В работе"),
    ("done", "Завершена"),
    ("cancelled", "Отменена"),
]
REQUEST_STATUS_LABELS: dict[str, str] = dict(STATUS_ORDER)

REQUEST_QUEUES: list[tuple[str, str]] = [
    ("farm_egor", "Фарм Егор (Telegram-бот)"),
]

_INT_RE = re.compile(r"^\d+$")
_CURRENCY_SYMBOLS_RE = re.compile(r"[$€£₽¥]")
_ACCOUNT_TYPE_ALIASES: dict[str, str] = {
    "автик": "avtik",
    "лог": "log",
    "бм+3": "bm3",
    "бм + 3": "bm3",
    "bm+3": "bm3",
    "bm + 3": "bm3",
}


def consumable_label(key: str | None) -> str:
    return CONSUMABLE_LABELS.get(str(key or ""), str(key or "—"))


def priority_label(key: str | None) -> str:
    return PRIORITY_LABELS.get(str(key or ""), str(key or "—"))


def status_label(key: str | None) -> str:
    return REQUEST_STATUS_LABELS.get(str(key or ""), str(key or "—"))


def format_cost(value: float | int | None, currency: str = "$") -> str:
    if value is None:
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(num):
        return "—"
    formatted = f"{num:,.2f}".rstrip("0").rstrip(".").replace(",", " ")
    cur = (currency or "").strip()
    return f"{cur}{formatted}" if cur == "$" else (f"{formatted} {cur}".strip() if cur else formatted)


def _clean_text(raw: Any, label: str, *, required: bool = True, max_len: int = 500) -> str:
    value = str(raw if raw is not None else "").strip()
    if required and not value:
        raise ValueError(f"Поле «{label}» обязательно для заполнения.")
    if len(value) > max_len:
        raise ValueError(f"Поле «{label}» должно быть не длиннее {max_len} символов.")
    return value


def validate_tag(raw: Any) -> str:
    return _clean_text(raw, "Тэг", required=True, max_len=120)


def validate_target_soc(raw: Any, *, needs_new_soc: bool = False) -> tuple[str, bool]:
    if needs_new_soc:
        return "", True
    value = _clean_text(raw, "Соц", required=True, max_len=300)
    return value, False


def validate_target_bm(raw: Any, *, needs_new_bm: bool = False) -> tuple[str, bool]:
    if needs_new_bm:
        return "", True
    value = _clean_text(raw, "БМ", required=True, max_len=300)
    return value, False


def validate_consumable_type(raw: Any) -> str:
    key = str(raw if raw is not None else "").strip().lower()
    if key in {k for k, _ in CONSUMABLE_TYPES}:
        return key
    if key in _ACCOUNT_TYPE_ALIASES:
        return _ACCOUNT_TYPE_ALIASES[key]
    for k, label in CONSUMABLE_TYPES:
        if key == label.lower():
            return k
    # Historical requests keep the old keys; new submissions must use the current list.
    if key in {k for k, _ in LEGACY_CONSUMABLE_TYPES}:
        return key
    for k, label in LEGACY_CONSUMABLE_TYPES:
        if key == label.lower():
            return k
    raise ValueError("Выберите вид рабочего аккаунта: Автик, лог или БМ+3.")


def validate_ad_accounts_count(raw: Any) -> int:
    text = str(raw if raw is not None else "").strip().replace(" ", "").replace("\u00a0", "")
    if isinstance(raw, bool) or not _INT_RE.match(text):
        raise ValueError("Количество рабочих аккаунтов должно быть целым положительным числом.")
    value = int(text)
    if value < 1 or value > 10000:
        raise ValueError("Количество рабочих аккаунтов должно быть от 1 до 10 000.")
    return value


def validate_tz_currency(raw: Any) -> str:
    return _clean_text(raw, "Тайм зона / валюта", required=False, max_len=160)


def validate_priority(raw: Any) -> str:
    key = str(raw if raw is not None else "").strip().lower()
    if key in PRIORITY_LABELS:
        return key
    for k, label in PRIORITIES:
        if key == label.lower():
            return k
    raise ValueError("Выберите приоритет: Обычный или Срочный.")


def validate_soc_name(raw: Any) -> str:
    return _clean_text(raw, "Название соца", required=True, max_len=300)


def validate_ad_account_ids(raw: Any) -> str:
    return _clean_text(raw, "ID рекламных кабинетов", required=True, max_len=2000)


def validate_cost(raw: Any) -> float:
    if isinstance(raw, bool):
        raise ValueError("Cost должен быть неотрицательным числом.")
    text = str(raw if raw is not None else "").strip()
    if not text:
        raise ValueError("Поле «Cost» обязательно для заполнения.")
    cleaned = _CURRENCY_SYMBOLS_RE.sub("", text).replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        value = float(cleaned)
    except ValueError:
        raise ValueError("Cost должен быть числом (например, 150 или 12,5).") from None
    if not math.isfinite(value) or value < 0:
        raise ValueError("Cost должен быть неотрицательным числом.")
    return round(value, 2)


def validate_creation_data(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize and validate all requester fields for a new department request."""
    needs_new_soc = bool(data.get("needs_new_soc"))
    needs_new_bm = bool(data.get("needs_new_bm"))
    tag = validate_tag(data.get("tag"))
    target_soc, needs_new_soc = validate_target_soc(data.get("target_soc"), needs_new_soc=needs_new_soc)
    target_bm, needs_new_bm = validate_target_bm(data.get("target_bm"), needs_new_bm=needs_new_bm)
    consumable_type = validate_consumable_type(data.get("consumable_type"))
    ad_accounts_count = validate_ad_accounts_count(data.get("ad_accounts_count"))
    tz_currency = validate_tz_currency(data.get("tz_currency"))
    priority = validate_priority(data.get("priority"))
    assigned_operator_tg_id = str(data.get("assigned_operator_tg_id") or "").strip()
    assigned_operator_name = str(data.get("assigned_operator_name") or "").strip()
    cleaned = {
        "tag": tag,
        "target_soc": target_soc,
        "needs_new_soc": needs_new_soc,
        "target_bm": target_bm,
        "needs_new_bm": needs_new_bm,
        "consumable_type": consumable_type,
        "ad_accounts_count": ad_accounts_count,
        "tz_currency": tz_currency,
        "priority": priority,
    }
    if assigned_operator_tg_id:
        cleaned["assigned_operator_tg_id"] = assigned_operator_tg_id
    if assigned_operator_name:
        cleaned["assigned_operator_name"] = assigned_operator_name
    return cleaned


def validate_completion_data(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize and validate all mandatory operator fields on completion."""
    soc_name = validate_soc_name(data.get("soc_name"))
    ad_account_ids = validate_ad_account_ids(data.get("ad_account_ids"))
    cost = validate_cost(data.get("cost"))
    return {
        "soc_name": soc_name,
        "ad_account_ids": ad_account_ids,
        "cost": cost,
    }


def soc_display(data: dict[str, Any]) -> str:
    if data.get("needs_new_soc"):
        return "Нужен новый соц"
    return (data.get("target_soc") or "").strip() or "—"


def bm_display(data: dict[str, Any]) -> str:
    if data.get("needs_new_bm"):
        return "Нужен новый БМ"
    value = (data.get("target_bm") or "").strip()
    return value or "—"


def format_creation_lines(data: dict[str, Any]) -> list[str]:
    """Return HTML-escaped lines summarizing creation fields for Telegram messages."""
    esc = html.escape
    prio = data.get("priority") or "normal"
    prio_text = f"<b>🔥 {esc(priority_label(prio))}</b>" if prio == "urgent" else esc(priority_label(prio))
    soc_text = "🆕 Нужен новый соц" if data.get("needs_new_soc") else esc(soc_display(data))
    bm_text = "🆕 Нужен новый БМ" if data.get("needs_new_bm") else esc(bm_display(data))
    lines = [
        f"<b>Тэг:</b> {esc(str(data.get('tag') or '—'))}",
    ]
    op_name = (data.get("assigned_operator_name") or "").strip()
    if op_name:
        lines.append(f"<b>Оператор:</b> {esc(op_name)}")
    lines.extend([
        f"<b>Соц:</b> {soc_text}",
        f"<b>БМ:</b> {bm_text}",
        f"<b>Вид рабочего аккаунта:</b> {esc(consumable_label(data.get('consumable_type')))}",
        f"<b>Кол-во рабочих аккаунтов:</b> {esc(str(data.get('ad_accounts_count') or '—'))}",
    ])
    tz_val = (data.get("tz_currency") or "").strip()
    if tz_val:
        lines.append(f"<b>Тайм зона / валюта:</b> {esc(tz_val)}")
    lines.append(f"<b>Приоритет:</b> {prio_text}")
    return lines


def format_completion_lines(data: dict[str, Any], *, currency: str = "$") -> list[str]:
    """Return HTML-escaped lines summarizing operator completion fields for Telegram messages."""
    esc = html.escape
    return [
        f"<b>Название соца:</b> {esc(str(data.get('soc_name') or '—'))}",
        f"<b>ID рабочих аккаунтов:</b> {esc(str(data.get('ad_account_ids') or '—'))}",
        f"<b>Cost:</b> {esc(format_cost(data.get('cost'), currency))}",
    ]
