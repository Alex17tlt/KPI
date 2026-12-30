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
    "account": "Кабинеты",
    "setup": "Сетап",
    "soc": "Соц",
    "bm": "БМ",
    "fan_page": "Фан пейдж",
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
    ("farm_requests", "Фарм (Telegram-бот)"),
]

SASHA_ACTION_TYPES: list[tuple[str, str]] = [
    ("issue", "Выдача"),
    ("unban", "Разбан"),
]
SASHA_ISSUE_KINDS: list[tuple[str, str]] = [
    ("issue_setup", "Сетап"),
    ("issue_soc", "Соц"),
    ("issue_bm", "БМ"),
    ("issue_account", "Кабинеты"),
    ("issue_fan_page", "Фан пейдж"),
]
SASHA_NEW_ISSUE_KIND_KEYS: frozenset[str] = frozenset(k for k, _ in SASHA_ISSUE_KINDS)
SASHA_SOC_PICK_KINDS: frozenset[str] = frozenset({"issue_bm", "issue_account", "issue_fan_page"})
SASHA_LEGACY_ISSUE_KINDS: frozenset[str] = frozenset()
REQUEST_KIND_OPTIONS: list[tuple[str, str]] = [
    ("standard", "Стандартная"),
    ("issue_soc", "Выдача · соц"),
    ("issue_bm", "Выдача · БМ"),
    ("issue_account", "Выдача · кабинеты"),
    ("issue_fan_page", "Выдача · фан пейдж"),
    ("issue_setup", "Выдача · сетап"),
]
REQUEST_KIND_LABELS: dict[str, str] = {
    "": "Стандартная",
    "standard": "Стандартная",
    "issue_soc": "Выдача · соц",
    "issue_bm": "Выдача · БМ",
    "issue_account": "Выдача · кабинеты",
    "issue_fan_page": "Выдача · фан пейдж",
    "issue_setup": "Выдача · сетап",
    "unban": "Разбан",
}
SASHA_KIND_CONSUMABLE: dict[str, str] = {
    "issue_soc": "soc",
    "issue_bm": "bm",
    "issue_account": "account",
    "issue_fan_page": "fan_page",
    "issue_setup": "setup",
}
SASHA_KIND_QTY_LABEL: dict[str, str] = {
    "issue_soc": "соцов",
    "issue_bm": "БМ",
    "issue_account": "кабинетов",
    "issue_fan_page": "фан пейджей",
    "issue_setup": "кабинетов",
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
_ISSUED_VALUE_SPLIT_RE = re.compile(r"[\n,;]+")
_CARD_NUMBER_RE = re.compile(r"^\d{13,19}$")
_CARD_STRIP_RE = re.compile(r"[\s\u00a0\-–—]+")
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
    return REQUEST_KIND_LABELS.get(raw, raw or "Стандартная")


def is_sasha_request_kind(key: str | None) -> bool:
    raw = str(key or "").strip()
    return raw in SASHA_NEW_ISSUE_KIND_KEYS or raw in SASHA_LEGACY_ISSUE_KINDS or raw == "unban" or raw == "issue_account"


def sasha_kind_needs_soc(key: str | None) -> bool:
    return str(key or "").strip() in SASHA_SOC_PICK_KINDS


def sasha_quantity_label(key: str | None) -> str:
    return SASHA_KIND_QTY_LABEL.get(str(key or "").strip(), "кабинетов")


def parse_issued_values(raw: Any) -> list[str]:
    """Split free-form issued names/IDs on commas, semicolons, or newlines."""
    if isinstance(raw, (list, tuple)):
        seen: set[str] = set()
        out: list[str] = []
        for item in raw:
            for value in parse_issued_values(item):
                key = value.lower()
                if key not in seen:
                    seen.add(key)
                    out.append(value)
        return out
    text = str(raw if raw is not None else "").strip()
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for part in _ISSUED_VALUE_SPLIT_RE.split(text):
        cleaned = part.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            out.append(cleaned[:300])
    return out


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


def format_cost_input(value: float | int | None) -> str:
    if value is None:
        return ""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(num):
        return ""
    return f"{num:.2f}".rstrip("0").rstrip(".") or "0"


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


def validate_ad_accounts_count(raw: Any, *, label: str = "рабочих аккаунтов") -> int:
    text = str(raw if raw is not None else "").strip().replace(" ", "").replace("\u00a0", "")
    if isinstance(raw, bool) or not _INT_RE.match(text):
        raise ValueError(f"Количество {label} должно быть целым положительным числом.")
    value = int(text)
    if value < 1 or value > 10000:
        raise ValueError(f"Количество {label} должно быть от 1 до 10 000.")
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


def validate_issued_values(raw: Any, label: str) -> tuple[str, list[str]]:
    values = parse_issued_values(raw)
    if not values:
        raise ValueError(f"Укажите хотя бы одно значение для поля «{label}».")
    joined = ", ".join(values)
    if len(joined) > 2000:
        raise ValueError(f"Поле «{label}» должно быть не длиннее 2000 символов.")
    return joined, values


def validate_bm_id(raw: Any) -> str:
    return _clean_text(raw, "ID бизнес-менеджера (БМ)", required=True, max_len=120)


def validate_ad_account_ids(raw: Any) -> str:
    value = _clean_text(raw, "ID рекламных кабинетов", required=True, max_len=2000)
    if not parse_ad_account_ids(value):
        raise ValueError("Укажите хотя бы один ID рекламного кабинета.")
    return value


def validate_single_ad_account_id(raw: Any) -> str:
    """Validate one normalized ad account ID (rejecting multi-ID lists)."""
    value = normalize_account_id(raw)
    if not value:
        raise ValueError("Поле «ID кабинета» обязательно для заполнения.")
    if _ACCOUNT_ID_SPLIT_RE.search(value):
        raise ValueError("Введите один ID кабинета за раз (без запятых, точек с запятой и пробелов).")
    if len(value) > 120:
        raise ValueError("Поле «ID кабинета» должно быть не длиннее 120 символов.")
    return value


def validate_card_number(raw: Any) -> str:
    """Validate a full card number (13–19 digits after stripping spaces and dashes)."""
    text = str(raw if raw is not None else "").strip()
    if not text:
        raise ValueError("Поле «Номер карты» обязательно для заполнения.")
    digits = _CARD_STRIP_RE.sub("", text)
    if not _CARD_NUMBER_RE.match(digits):
        raise ValueError("Номер карты должен содержать от 13 до 19 цифр (можно с пробелами или дефисами).")
    return digits


def parse_ad_account_cards(raw: Any) -> list[dict[str, str]]:
    """Normalize a list of `{account_id, card_number}` dicts without raising on partial historical data."""
    if not isinstance(raw, list):
        return []
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        account_id = normalize_account_id(item.get("account_id"))
        card_number = _CARD_STRIP_RE.sub("", str(item.get("card_number") or "").strip())
        if not account_id:
            continue
        key = account_id.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append({"account_id": account_id[:120], "card_number": card_number[:64]})
    return out


def validate_result_text(raw: Any) -> str:
    return _clean_text(raw, "Результат", required=True, max_len=3500)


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


def _preserve_operator_creation_meta(source: dict[str, Any], cleaned: dict[str, Any]) -> dict[str, Any]:
    """Copy farmer-created (off-bot) provenance flags when present."""
    if not source.get("created_by_operator"):
        return cleaned
    cleaned["created_by_operator"] = True
    by_id = str(source.get("created_by_operator_tg_id") or "").strip()[:32]
    by_name = str(source.get("created_by_operator_name") or "").strip()[:200]
    req_id = str(source.get("on_behalf_requester_tg_id") or "").strip()[:32]
    req_name = str(source.get("on_behalf_requester_name") or "").strip()[:200]
    if by_id:
        cleaned["created_by_operator_tg_id"] = by_id
    if by_name:
        cleaned["created_by_operator_name"] = by_name
    if req_id:
        cleaned["on_behalf_requester_tg_id"] = req_id
    if req_name:
        cleaned["on_behalf_requester_name"] = req_name
    return cleaned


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
    return _preserve_operator_creation_meta(data, cleaned)


def _validate_ad_account_cards_pairs(raw_cards: Any) -> tuple[list[dict[str, str]], list[str], str]:
    """Validate non-empty list of unique `{account_id, card_number}` pairs."""
    if not isinstance(raw_cards, list) or not raw_cards:
        raise ValueError("Укажите пары «ID кабинета — номер карты» для каждого созданного кабинета.")
    pairs: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for item in raw_cards:
        if not isinstance(item, dict):
            raise ValueError("Некорректный формат пары «ID кабинета — номер карты».")
        acct_id = validate_single_ad_account_id(item.get("account_id"))
        key = acct_id.lower()
        if key in seen_ids:
            raise ValueError(f"ID кабинета {acct_id} указан дважды.")
        seen_ids.add(key)
        card_num = validate_card_number(item.get("card_number"))
        pairs.append({"account_id": acct_id, "card_number": card_num})
    ids_list = [p["account_id"] for p in pairs]
    return pairs, ids_list, ", ".join(ids_list)


def validate_completion_data(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize and validate all mandatory operator fields on completion (standard farmer)."""
    soc_name = validate_soc_name(data.get("soc_name"))
    pairs, ids_list, ids_text = _validate_ad_account_cards_pairs(data.get("ad_account_cards"))
    cost = validate_cost(data.get("cost"))
    cleaned: dict[str, Any] = {
        "soc_name": soc_name,
        "ad_account_ids": ids_text,
        "ad_account_ids_list": ids_list,
        "ad_account_cards": pairs,
        "cost": cost,
    }
    raw_result = str(data.get("result") or "").strip()
    if raw_result:
        cleaned["result"] = validate_result_text(raw_result)
    return cleaned


def validate_sasha_creation_data(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize and validate requester fields for Sasha's strict flow."""
    tag = validate_tag(data.get("tag"))
    kind = str(data.get("request_kind") or "").strip()
    allowed = SASHA_NEW_ISSUE_KIND_KEYS | SASHA_LEGACY_ISSUE_KINDS
    if kind not in allowed:
        raise ValueError("Выберите тип выдачи: Сетап, Соц, БМ, Кабинеты или Фан пейдж.")
    qty_label = sasha_quantity_label(kind)
    ad_accounts_count = validate_ad_accounts_count(data.get("ad_accounts_count"), label=qty_label)
    assigned_operator_tg_id = str(data.get("assigned_operator_tg_id") or "").strip()
    assigned_operator_name = str(data.get("assigned_operator_name") or "").strip()

    cleaned: dict[str, Any] = {
        "request_kind": kind,
        "tag": tag,
        "ad_accounts_count": ad_accounts_count,
        "needs_new_soc": kind in ("issue_setup", "issue_soc"),
        "needs_new_bm": kind in ("issue_setup", "issue_bm"),
        "target_soc": "",
        "target_bm": "",
        "consumable_type": SASHA_KIND_CONSUMABLE.get(kind, "account"),
        "tz_currency": "",
        "priority": "normal",
    }
    if sasha_kind_needs_soc(kind):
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
    return _preserve_operator_creation_meta(data, cleaned)


def validate_sasha_completion_data(
    data: dict[str, Any],
    *,
    request_kind: str,
    creation_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize and validate Sasha's completion fields according to request kind."""
    c_data = creation_data or {}
    cleaned: dict[str, Any]

    if request_kind == "issue_soc":
        joined, names = validate_issued_values(data.get("soc_names") or data.get("soc_name"), "Названия соцов")
        cleaned = {
            "soc_name": names[0],
            "soc_names": names,
            "soc_names_text": joined,
        }
    elif request_kind == "issue_bm":
        joined, bm_ids = validate_issued_values(data.get("bm_ids") or data.get("bm_id"), "ID БМ")
        cleaned = {
            "bm_id": bm_ids[0][:120],
            "bm_ids": [v[:120] for v in bm_ids],
            "bm_ids_text": joined,
        }
        soc_name = str(data.get("soc_name") or c_data.get("target_soc") or "").strip()
        if soc_name:
            cleaned["soc_name"] = soc_name[:300]
    elif request_kind == "issue_fan_page":
        joined, pages = validate_issued_values(
            data.get("fan_page_ids") or data.get("fan_pages") or data.get("fan_page_ids_text"),
            "Фан пейдж",
        )
        cleaned = {
            "fan_page_ids": pages,
            "fan_page_ids_text": joined,
        }
        soc_name = str(data.get("soc_name") or c_data.get("target_soc") or "").strip()
        if soc_name:
            cleaned["soc_name"] = soc_name[:300]
        bm_id = str(data.get("bm_id") or c_data.get("bm_id") or "").strip()
        if bm_id:
            cleaned["bm_id"] = bm_id[:120]
    elif request_kind in ("issue_setup", "issue_account"):
        pairs, ids_list, ids_text = _validate_ad_account_cards_pairs(data.get("ad_account_cards"))
        if request_kind == "issue_setup":
            soc_name = validate_soc_name(data.get("soc_name"))
            bm_id = validate_bm_id(data.get("bm_id"))
            cleaned = {
                "soc_name": soc_name,
                "bm_id": bm_id,
                "ad_account_ids": ids_text,
                "ad_account_ids_list": ids_list,
                "ad_account_cards": pairs,
            }
        else:
            cleaned = {
                "ad_account_ids": ids_text,
                "ad_account_ids_list": ids_list,
                "ad_account_cards": pairs,
            }
            soc_name = str(data.get("soc_name") or c_data.get("target_soc") or "").strip()
            if soc_name:
                cleaned["soc_name"] = soc_name[:300]
            bm_id = str(data.get("bm_id") or c_data.get("bm_id") or "").strip()
            if bm_id:
                cleaned["bm_id"] = bm_id[:120]
    else:
        raise ValueError(f"Неизвестный тип заявки: {request_kind or '—'}.")

    cleaned["cost"] = validate_cost(data.get("cost"))
    raw_result = str(data.get("result") or "").strip()
    if raw_result:
        cleaned["result"] = validate_result_text(raw_result)
    return cleaned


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
    prefix: list[str] = []
    if data.get("created_by_operator"):
        by_name = str(data.get("created_by_operator_name") or "").strip()
        if by_name:
            prefix.append(f"<b>Создано фармером:</b> {esc(by_name)} (вне бота)")
        else:
            prefix.append("<b>Создано фармером (вне бота)</b>")
        on_behalf = str(data.get("on_behalf_requester_name") or "").strip()
        if on_behalf:
            prefix.append(f"<b>Заказчик:</b> {esc(on_behalf)}")
    if is_sasha_request_kind(kind) and kind != "unban":
        lines = [*prefix, f"<b>Тэг:</b> {esc(str(data.get('tag') or '—'))}"]
        op_name = (data.get("assigned_operator_name") or "").strip()
        if op_name:
            lines.append(f"<b>Фармер:</b> {esc(op_name)}")
        lines.append(f"<b>Тип:</b> {esc(request_kind_label(kind))}")
        if sasha_kind_needs_soc(kind):
            lines.append(f"<b>Соц:</b> {esc(str(data.get('target_soc') or '—'))}")
            bm_val = str(data.get("bm_id") or "").strip()
            if bm_val:
                lines.append(f"<b>БМ ID:</b> {esc(bm_val)}")
        qty_label = sasha_quantity_label(kind)
        lines.append(f"<b>Кол-во ({esc(qty_label)}):</b> {esc(str(data.get('ad_accounts_count') or '—'))}")
        return lines

    prio = data.get("priority") or "normal"
    prio_text = f"<b>🔥 {esc(priority_label(prio))}</b>" if prio == "urgent" else esc(priority_label(prio))
    soc_text = "🆕 Нужен новый соц" if data.get("needs_new_soc") else esc(soc_display(data))
    bm_text = "🆕 Нужен новый БМ" if data.get("needs_new_bm") else esc(bm_display(data))
    lines = [
        *prefix,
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
    include_result: bool = True,
) -> list[str]:
    """Return HTML-escaped lines summarizing operator completion fields for Telegram messages."""
    esc = html.escape
    kind = str(request_kind or "").strip()
    if kind == "issue_soc":
        names = data.get("soc_names") if isinstance(data.get("soc_names"), list) else parse_issued_values(data.get("soc_names_text") or data.get("soc_name"))
        lines = [f"<b>Соцы:</b> {esc(', '.join(str(x) for x in names) or str(data.get('soc_name') or '—'))}"]
    elif kind == "issue_bm":
        lines = []
        soc_val = str(data.get("soc_name") or "").strip()
        if soc_val:
            lines.append(f"<b>Соц:</b> {esc(soc_val)}")
        bm_text = str(data.get("bm_ids_text") or data.get("bm_id") or "—")
        lines.append(f"<b>ID БМ:</b> {esc(bm_text)}")
    elif kind == "issue_fan_page":
        lines = []
        soc_val = str(data.get("soc_name") or "").strip()
        if soc_val:
            lines.append(f"<b>Соц:</b> {esc(soc_val)}")
        pages = data.get("fan_page_ids") if isinstance(data.get("fan_page_ids"), list) else parse_issued_values(data.get("fan_page_ids_text"))
        lines.append(f"<b>Фан пейдж:</b> {esc(', '.join(str(x) for x in pages) or '—')}")
    elif kind == "issue_account":
        lines = []
        soc_val = str(data.get("soc_name") or "").strip()
        if soc_val:
            lines.append(f"<b>Соц:</b> {esc(soc_val)}")
        bm_val = str(data.get("bm_id") or "").strip()
        if bm_val:
            lines.append(f"<b>БМ ID:</b> {esc(bm_val)}")
        pairs = parse_ad_account_cards(data.get("ad_account_cards"))
        if pairs:
            lines.append("<b>Кабинеты и карты:</b>")
            for pair in pairs:
                card_part = f" — карта <code>{esc(pair['card_number'])}</code>" if pair["card_number"] else ""
                lines.append(f"• <code>{esc(pair['account_id'])}</code>{card_part}")
        else:
            lines.append(f"<b>ID кабинетов:</b> {esc(str(data.get('ad_account_ids') or '—'))}")
    elif kind == "issue_setup":
        lines = [
            f"<b>Название соца:</b> {esc(str(data.get('soc_name') or '—'))}",
            f"<b>ID БМ:</b> {esc(str(data.get('bm_id') or '—'))}",
        ]
        pairs = parse_ad_account_cards(data.get("ad_account_cards"))
        if pairs:
            lines.append("<b>Кабинеты и карты:</b>")
            for pair in pairs:
                card_part = f" — карта <code>{esc(pair['card_number'])}</code>" if pair["card_number"] else ""
                lines.append(f"• <code>{esc(pair['account_id'])}</code>{card_part}")
        else:
            lines.append(f"<b>ID кабинетов:</b> {esc(str(data.get('ad_account_ids') or '—'))}")
    else:
        lines = [f"<b>Название соца:</b> {esc(str(data.get('soc_name') or '—'))}"]
        pairs = parse_ad_account_cards(data.get("ad_account_cards"))
        if pairs:
            lines.append("<b>Кабинеты и карты:</b>")
            for pair in pairs:
                card_part = f" — карта <code>{esc(pair['card_number'])}</code>" if pair["card_number"] else ""
                lines.append(f"• <code>{esc(pair['account_id'])}</code>{card_part}")
        else:
            lines.append(f"<b>ID рабочих аккаунтов:</b> {esc(str(data.get('ad_account_ids') or '—'))}")
        lines.append(f"<b>Cost:</b> {esc(format_cost(data.get('cost'), currency))}")
    if kind in ("issue_soc", "issue_bm", "issue_fan_page", "issue_account", "issue_setup") and data.get("cost") is not None:
        lines.append(f"<b>Cost:</b> {esc(format_cost(data.get('cost'), currency))}")
    result = str(data.get("result") or "").strip()
    if include_result and result:
        lines.append(f"<b>Результат:</b> {esc(result)}")
    return lines
