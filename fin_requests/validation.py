"""Validation, decimal parsing, timezone helpers, and log redaction."""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from fin_requests.config import settings

_AMOUNT_RE = re.compile(r"^\d+(?:[.,]\d+)?$")
_DATE_DMY_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$")
_DATE_ISO_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_TG_ID_RE = re.compile(r"^\d{3,20}$")
_SLACK_ID_RE = re.compile(r"^[UW][A-Z0-9]{5,20}$")


class ValidationError(ValueError):
    """User-facing validation error with a clear Russian message."""


def get_tz() -> ZoneInfo:
    return ZoneInfo(settings.timezone)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def utcnow_iso() -> str:
    return utcnow().replace(microsecond=0).isoformat()


def format_local_dt(iso_str: str | None, *, include_seconds: bool = False) -> str:
    """Format an ISO timestamp in the configured timezone (default Europe/Moscow)."""
    if not iso_str:
        return ""
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(get_tz())
    fmt = "%d.%m.%Y %H:%M:%S" if include_seconds else "%d.%m.%Y %H:%M"
    return local.strftime(fmt)


def today_local() -> date:
    return utcnow().astimezone(get_tz()).date()


def parse_amount(raw: str | int | float | Decimal, decimals: int) -> tuple[str, Decimal]:
    """Validate a strictly positive amount with at most `decimals` fractional digits.

    Returns `(canonical_str, Decimal)` WITHOUT rounding.
    """
    if isinstance(raw, bool):
        raise ValidationError("Введите корректное число больше нуля.")
    s = str(raw).strip().replace("\xa0", "").replace(" ", "")
    if not s:
        raise ValidationError("Сумма обязательна. Введите число больше нуля.")
    if s.startswith("-"):
        raise ValidationError("Сумма должна быть больше нуля.")
    if not _AMOUNT_RE.match(s):
        raise ValidationError(
            "Неверный формат суммы. Используйте только цифры и точку/запятую (например: 1500 или 1500.50)."
        )
    normalized = s.replace(",", ".")
    parts = normalized.split(".")
    if len(parts) == 2 and len(parts[1]) > decimals:
        if decimals == 0:
            raise ValidationError("Для этой валюты сумма должна быть целым числом без копеек/знаков.")
        raise ValidationError(
            f"Для этой валюты допускается не более {decimals} знаков после разделителя."
        )
    try:
        dec = Decimal(normalized)
    except InvalidOperation:
        raise ValidationError("Не удалось распознать сумму.") from None
    if dec <= 0:
        raise ValidationError("Сумма должна быть строго больше нуля.")

    # Preserve exact precision with no rounding (strip insignificant trailing zeros only if user didn't need them?
    # Keep normalized literal without rounding; canonicalize leading zeros like 0010.50 -> 10.50).
    int_part = parts[0].lstrip("0") or "0"
    canonical = f"{int_part}.{parts[1]}" if len(parts) == 2 else int_part
    return canonical, dec


def parse_return_date(raw: str) -> str:
    """Parse a return/postpone date as YYYY-MM-DD (accepts DD.MM.YYYY or YYYY-MM-DD)."""
    s = (raw or "").strip()
    m = _DATE_DMY_RE.match(s)
    if m:
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = _DATE_ISO_RE.match(s)
        if not m:
            raise ValidationError(
                "Укажите дату в формате ДД.ММ.ГГГГ (например: 25.12.2026) или ГГГГ-ММ-ДД."
            )
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        parsed = date(year, month, day)
    except ValueError:
        raise ValidationError("Такой календарной даты не существует.") from None
    if parsed < today_local():
        raise ValidationError("Дата возврата к задаче не может быть в прошлом.")
    return parsed.isoformat()


def format_date_ru(iso_date: str | None) -> str:
    if not iso_date:
        return ""
    try:
        return date.fromisoformat(iso_date[:10]).strftime("%d.%m.%Y")
    except ValueError:
        return iso_date


def require_non_empty_text(raw: str | None, field_name: str, *, max_len: int = 2000) -> str:
    text = (raw or "").strip()
    if not text:
        raise ValidationError(f"Поле «{field_name}» обязательно и не может быть пустым.")
    if len(text) > max_len:
        raise ValidationError(f"Поле «{field_name}» слишком длинное (макс. {max_len} символов).")
    return text


def validate_tg_id(raw: str | None) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s == "-":
        return None
    if not _TG_ID_RE.match(s):
        raise ValidationError("Telegram user_id должен состоять только из цифр.")
    return s


def validate_slack_id(raw: str | None) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip().upper()
    if not s or s == "-":
        return None
    if not _SLACK_ID_RE.match(s):
        raise ValidationError("Slack user_id должен иметь формат вида U01234ABCDE.")
    return s


def validate_currency_code(raw: str) -> str:
    code = (raw or "").strip().upper()
    if not re.match(r"^[A-Z0-9]{2,10}$", code):
        raise ValidationError("Код валюты должен содержать 2–10 латинских букв/цифр (например: USD, USDT, RUB).")
    return code


def validate_decimals(raw: str | int) -> int:
    try:
        val = int(str(raw).strip())
    except ValueError:
        raise ValidationError("Количество знаков после запятой должно быть целым числом от 0 до 8.") from None
    if not (0 <= val <= 8):
        raise ValidationError("Количество знаков после запятой должно быть от 0 до 8.")
    return val


def redact_sensitive(text: str | None, *, keep_len: int = 0) -> str:
    """Redact requisites/secrets before writing to application logs."""
    if not text:
        return ""
    s = str(text)
    if keep_len <= 0:
        return f"[REDACTED len={len(s)}]"
    if len(s) <= keep_len * 2:
        return f"[REDACTED len={len(s)}]"
    return f"{s[:keep_len]}***{s[-keep_len:]}"


def neutralize_formula(value: str | None) -> str:
    """Defense-in-depth against spreadsheet formula injection even if RAW mode changes."""
    if value is None:
        return ""
    s = str(value)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s
