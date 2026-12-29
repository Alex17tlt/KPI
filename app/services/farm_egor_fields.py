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
SASHA_CONSUMABLE_LABELS: dict[str, str] = {
    "account": "Кабинет",
    "setup": "Сетап",
}
CONSUMABLE_LABELS: dict[str, str] = dict(CONSUMABLE_TYPES + LEGACY_CONSUMABLE_TYPES) | SASHA_CONSUMABLE_LABELS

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

SASHA_ACTION_TYPES: list[tuple[str, str]] = [
    ("issue", "Выдача"),
    ("unban", "Разбан"),
]
SASHA_ISSUE_KINDS: list[tuple[str, str]] = [
    ("issue_account", "Кабинет"),
    ("issue_setup", "Сетап"),
]
REQUEST_KIND_OPTIONS: list[tuple[str, str]] = [
    ("standard", "Стандартная (Егор)"),
    ("issue_account", "Выдача · кабинет"),
    ("issue_setup", "Выдача · сетап"),
]
REQUEST_KIND_LABELS: dict[str, str] = {
    "": "Стандартная (Егор)",
    "standard": "Стандартная (Егор)",
    "issue_account": "Выдача · кабинет",
    "issue_setup": "Выдача · сетап",
    "unban": "Разбан",
}
AD_ACCOUNT_STATUS_OPTIONS: list[tuple[str, str]] = [
    ("active", "Активен"),
    ("banned", "Бан"),
    ("unban_requested", "Запрошен разбан"),
    ("unknown", "Неизвестно"),
]
AD_ACCOUNT_STATUS_LABELS: dict[str, str] = dict(AD_ACCOUNT_STATUS_OPTIONS)

_INT_RE = re.compile(r"^\d+$")
_CURRENCY_SYMBOLS_RE = re.compile(r"[$€£₽¥]")
_ACCOUNT_ID_SPLIT_RE = re.compile(r"[\s,;]+")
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


def request_kind_label(key: str | None) -> str:
    raw = str(key or "").strip()
    return REQUEST_KIND_LABELS.get(raw, raw or "Стандартная (Егор)")


def is_sasha_request_kind(key: str | None) -> bool:
    return str(key or "").strip() in ("issue_account", "issue_setup", "unban")


def ad_account_status_label(key: str | None) -> str:
    return AD_ACCOUNT_STATUS_LABELS.get(str(key or ""), str(key or "—"))


def normalize_account_id(raw: Any) -> str:
    text = str(raw if raw is not None else "").strip()
    if text.startswith("#"):
        text = text[1:].strip()
    return text


def parse_ad_account_ids(raw: Any) -> list[str]:
    """Split a free-form list of ad account IDs into deduplicated normalized strings."""
    text = str(raw if raw is not None else "").strip()
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for part in _ACCOUNT_ID_SPLIT_RE.split(text):
        cleaned = normalize_account_id(part)
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            out.append(cleaned[:120])
    return out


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


def validate_bm_id(raw: Any) -> str:
    return _clean_text(raw, "ID бизнес-менеджера (БМ)", required=True, max_len=120)


def validate_ad_account_ids(raw: Any) -> str:
    value = _clean_text(raw, "ID рекламных кабинетов", required=True, max_len=2000)
    if not parse_ad_account_ids(value):
        raise ValueError("Укажите хотя бы один ID рекламного кабинета.")
    return value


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
    """Normalize and validate all mandatory operator fields on completion (Egor)."""
    soc_name = validate_soc_name(data.get("soc_name"))
    ad_account_ids = validate_ad_account_ids(data.get("ad_account_ids"))
    cost = validate_cost(data.get("cost"))
    return {
        "soc_name": soc_name,
        "ad_account_ids": ad_account_ids,
        "cost": cost,
    }


def validate_sasha_creation_data(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize and validate requester fields for Sasha's strict flow."""
    tag = validate_tag(data.get("tag"))
    kind = str(data.get("request_kind") or "").strip()
    if kind not in ("issue_account", "issue_setup"):
        raise ValueError("Выберите тип выдачи: Кабинет или Сетап.")
    ad_accounts_count = validate_ad_accounts_count(data.get("ad_accounts_count"))
    assigned_operator_tg_id = str(data.get("assigned_operator_tg_id") or "").strip()
    assigned_operator_name = str(data.get("assigned_operator_name") or "").strip()

    cleaned: dict[str, Any] = {
        "request_kind": kind,
        "tag": tag,
        "ad_accounts_count": ad_accounts_count,
        "needs_new_soc": kind == "issue_setup",
        "needs_new_bm": kind == "issue_setup",
        "target_soc": "",
        "target_bm": "",
        "consumable_type": "account" if kind == "issue_account" else "setup",
        "tz_currency": "",
        "priority": "normal",
    }
    if kind == "issue_account":
        target_soc = _clean_text(data.get("target_soc"), "Соц", required=True, max_len=300)
        cleaned["target_soc"] = target_soc
        bm_id = str(data.get("bm_id") or "").strip()[:120]
        if bm_id:
            cleaned["bm_id"] = bm_id
            cleaned["target_bm"] = bm_id
        soc_id = data.get("social_account_id")
        if soc_id is not None and str(soc_id).strip().isdigit():
            cleaned["social_account_id"] = int(soc_id)
    if assigned_operator_tg_id:
        cleaned["assigned_operator_tg_id"] = assigned_operator_tg_id
    if assigned_operator_name:
        cleaned["assigned_operator_name"] = assigned_operator_name
    return cleaned


def validate_sasha_completion_data(
    data: dict[str, Any],
    *,
    request_kind: str,
    creation_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize and validate Sasha's completion fields according to request kind."""
    ad_account_ids = validate_ad_account_ids(data.get("ad_account_ids"))
    ids_list = parse_ad_account_ids(ad_account_ids)
    c_data = creation_data or {}

    if request_kind == "issue_setup":
        soc_name = validate_soc_name(data.get("soc_name"))
        bm_id = validate_bm_id(data.get("bm_id"))
        return {
            "soc_name": soc_name,
            "bm_id": bm_id,
            "ad_account_ids": ad_account_ids,
            "ad_account_ids_list": ids_list,
        }
    if request_kind == "issue_account":
        result: dict[str, Any] = {
            "ad_account_ids": ad_account_ids,
            "ad_account_ids_list": ids_list,
        }
        soc_name = str(data.get("soc_name") or c_data.get("target_soc") or "").strip()
        if soc_name:
            result["soc_name"] = soc_name[:300]
        bm_id = str(data.get("bm_id") or c_data.get("bm_id") or "").strip()
        if bm_id:
            result["bm_id"] = bm_id[:120]
        return result
    raise ValueError(f"Неизвестный тип заявки Саши: {request_kind or '—'}.")


def soc_display(data: dict[str, Any]) -> str:
    if data.get("needs_new_soc"):
        return "Нужен новый соц"
    return (data.get("target_soc") or "").strip() or "—"


def bm_display(data: dict[str, Any]) -> str:
    if data.get("needs_new_bm"):
        return "Нужен новый БМ"
    value = (data.get("target_bm") or data.get("bm_id") or "").strip()
    return value or "—"


def format_creation_lines(data: dict[str, Any]) -> list[str]:
    """Return HTML-escaped lines summarizing creation fields for Telegram messages."""
    esc = html.escape
    kind = str(data.get("request_kind") or "").strip()
    if kind in ("issue_account", "issue_setup"):
        lines = [f"<b>Тэг:</b> {esc(str(data.get('tag') or '—'))}"]
        op_name = (data.get("assigned_operator_name") or "").strip()
        if op_name:
            lines.append(f"<b>Фармер:</b> {esc(op_name)}")
        lines.append(f"<b>Тип:</b> {esc(request_kind_label(kind))}")
        if kind == "issue_account":
            lines.append(f"<b>Соц:</b> {esc(str(data.get('target_soc') or '—'))}")
            bm_val = str(data.get("bm_id") or "").strip()
            if bm_val:
                lines.append(f"<b>БМ ID:</b> {esc(bm_val)}")
        lines.append(f"<b>Кол-во кабинетов:</b> {esc(str(data.get('ad_accounts_count') or '—'))}")
        return lines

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


def format_completion_lines(
    data: dict[str, Any],
    *,
    currency: str = "$",
    request_kind: str = "",
) -> list[str]:
    """Return HTML-escaped lines summarizing operator completion fields for Telegram messages."""
    esc = html.escape
    kind = str(request_kind or "").strip()
    if kind == "issue_account":
        lines: list[str] = []
        soc_val = str(data.get("soc_name") or "").strip()
        if soc_val:
            lines.append(f"<b>Соц:</b> {esc(soc_val)}")
        bm_val = str(data.get("bm_id") or "").strip()
        if bm_val:
            lines.append(f"<b>БМ ID:</b> {esc(bm_val)}")
        lines.append(f"<b>ID кабинетов:</b> {esc(str(data.get('ad_account_ids') or '—'))}")
        return lines
    if kind == "issue_setup":
        return [
            f"<b>Название соца:</b> {esc(str(data.get('soc_name') or '—'))}",
            f"<b>ID БМ:</b> {esc(str(data.get('bm_id') or '—'))}",
            f"<b>ID кабинетов:</b> {esc(str(data.get('ad_account_ids') or '—'))}",
        ]
    return [
        f"<b>Название соца:</b> {esc(str(data.get('soc_name') or '—'))}",
        f"<b>ID рабочих аккаунтов:</b> {esc(str(data.get('ad_account_ids') or '—'))}",
        f"<b>Cost:</b> {esc(format_cost(data.get('cost'), currency))}",
    ]
