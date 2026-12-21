"""Read the confirmed commercial spend for a month from the shared Google Sheet."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import gspread

from app.config import BASE_DIR, settings

MONTH_COLUMN = "месяц"
SPEND_TOTAL_COLUMN = "спенд итого"

_RU_MONTHS = {
    "январь": 1, "января": 1, "янв": 1,
    "февраль": 2, "февраля": 2, "фев": 2,
    "март": 3, "марта": 3, "мар": 3,
    "апрель": 4, "апреля": 4, "апр": 4,
    "май": 5, "мая": 5,
    "июнь": 6, "июня": 6, "июн": 6,
    "июль": 7, "июля": 7, "июл": 7,
    "август": 8, "августа": 8, "авг": 8,
    "сентябрь": 9, "сентября": 9, "сен": 9, "сент": 9,
    "октябрь": 10, "октября": 10, "окт": 10,
    "ноябрь": 11, "ноября": 11, "ноя": 11, "нояб": 11,
    "декабрь": 12, "декабря": 12, "дек": 12,
}


class SheetError(ValueError):
    """A user-facing problem with the spreadsheet or its data."""


@dataclass(frozen=True)
class SheetSpend:
    value: float
    row: int
    sheet_title: str
    spreadsheet_title: str

    def evidence(self) -> str:
        return (f"Google Таблица «{self.spreadsheet_title}», лист «{self.sheet_title}», "
                f"строка {self.row}, столбец «Спенд итого»")


def _norm(value) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower().replace("ё", "е"))


def _month_from_date(value: date) -> str:
    return f"{value.year:04d}-{value.month:02d}"


def parse_sheet_month(value) -> str | None:
    """Return YYYY-MM for the month labels used in the sheet."""
    if isinstance(value, (datetime, date)):
        return _month_from_date(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Google Sheets date serial (days since 1899-12-30).
        if 20_000 <= value <= 80_000:
            return _month_from_date(date(1899, 12, 30) + timedelta(days=int(value)))
        return None
    s = _norm(value)
    if not s:
        return None
    m = re.match(r"^(\d{4})[-./](\d{1,2})(?:[-./]\d{1,2})?(?:[t\s].*)?$", s)
    if m and 1 <= int(m.group(2)) <= 12:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}"
    m = re.match(r"^(\d{1,2})[./](\d{4})$", s)
    if m and 1 <= int(m.group(1)) <= 12:
        return f"{int(m.group(2)):04d}-{int(m.group(1)):02d}"
    m = re.match(r"^(\d{1,2})[./](\d{1,2})[./](\d{4})$", s)
    if m and 1 <= int(m.group(2)) <= 12:
        return f"{int(m.group(3)):04d}-{int(m.group(2)):02d}"
    year = re.search(r"\b(20\d{2})\b", s)
    if year:
        for word in re.findall(r"[а-я]+", s):
            if word in _RU_MONTHS:
                return f"{int(year.group(1)):04d}-{_RU_MONTHS[word]:02d}"
    return None


def parse_sheet_number(value) -> float | None:
    """Parse a numeric cell, including currency signs and thousands separators."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    s = str(value).strip().replace("\xa0", "").replace(" ", "").replace("−", "-")
    s = re.sub(r"(?i)(usd|eur|rub|руб\.?)", "", s)
    s = s.replace("$", "").replace("€", "").replace("₽", "")
    negative = s.startswith("(") and s.endswith(")")
    if negative:
        s = s[1:-1]
    if not re.search(r"\d", s):
        return None
    if "." in s and "," in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts) == 2 and 1 <= len(parts[1]) <= 2:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    elif s.count(".") == 1:
        left, right = s.split(".")
        if len(right) == 3 and 1 <= len(left) <= 3:
            s = left + right
    elif s.count(".") > 1:
        s = s.replace(".", "")
    try:
        number = float(s)
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return -number if negative else number


def _header_positions(rows: list[list]) -> tuple[int, int, int] | None:
    for index, row in enumerate(rows[:30]):
        names = [_norm(cell) for cell in row]
        if MONTH_COLUMN in names and SPEND_TOTAL_COLUMN in names:
            return index, names.index(MONTH_COLUMN), names.index(SPEND_TOTAL_COLUMN)
    return None


def spend_from_rows(rows: list[list], month: str) -> tuple[float, int] | None:
    """Find the last non-empty Спенд итого row for `month`; returns (value, sheet row number)."""
    header = _header_positions(rows)
    if header is None:
        return None
    header_index, month_col, value_col = header
    found = None
    for index in range(header_index + 1, len(rows)):
        row = rows[index]
        if max(month_col, value_col) >= len(row):
            continue
        if parse_sheet_month(row[month_col]) != month:
            continue
        value = parse_sheet_number(row[value_col])
        if value is not None:
            found = (value, index + 1)  # 1-based spreadsheet row
    return found


def _credentials_path() -> Path:
    path = Path(settings.SPREADSHEET_CREDS_FILE)
    return path if path.is_absolute() else BASE_DIR / path


def is_configured() -> bool:
    return _credentials_path().is_file()


def _client():
    path = _credentials_path()
    if not path.is_file():
        raise SheetError("Файл доступа к Google Таблице не найден: spreadsheet_creds.json.")
    try:
        return gspread.service_account(filename=str(path))
    except Exception:
        raise SheetError("Не удалось авторизоваться в Google Таблице по spreadsheet_creds.json.") from None


def _spreadsheets(client):
    if settings.SPEND_SHEET_URL:
        return [client.open_by_url(settings.SPEND_SHEET_URL)]
    if settings.SPEND_SHEET_ID:
        return [client.open_by_key(settings.SPEND_SHEET_ID)]
    try:
        return list(client.openall())
    except Exception:
        raise SheetError("Не удалось получить список Google Таблиц, доступных сервисному аккаунту.") from None


def fetch_spend_for_month(month: str, *, client=None) -> SheetSpend:
    """Read the Спенд итого cell for YYYY-MM from the configured/shared spreadsheet."""
    client = client or _client()
    try:
        books = _spreadsheets(client)
    except SheetError:
        raise
    except Exception:
        raise SheetError("Не удалось открыть Google Таблицу. Проверьте доступ сервисного аккаунта.") from None
    if not books:
        raise SheetError("Сервисному аккаунту не доступна ни одна Google Таблица.")
    wanted_tab = settings.SPEND_SHEET_TAB.strip().lower()
    for book in books:
        try:
            worksheets = book.worksheets()
        except Exception:
            continue
        for worksheet in worksheets:
            if wanted_tab and _norm(worksheet.title) != _norm(wanted_tab):
                continue
            try:
                rows = worksheet.get_all_values(value_render_option=gspread.utils.ValueRenderOption.unformatted)
            except Exception:
                continue
            found = spend_from_rows(rows, month)
            if found is not None:
                value, row = found
                return SheetSpend(value, row, worksheet.title, getattr(book, "title", "Без названия"))
    where = f"лист «{settings.SPEND_SHEET_TAB}»" if settings.SPEND_SHEET_TAB else "листы таблицы"
    raise SheetError(f"В Google Таблице ({where}) не найдена заполненная строка «Спенд итого» за {month}.")
