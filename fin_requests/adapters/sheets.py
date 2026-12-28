"""Google Sheets sync adapter adhering strictly to TZ section 6.

Key guarantees:
1. Never adds, renames, reorders, or clears header columns on any worksheet.
2. Reads each worksheet's header row dynamically and fills ONLY known columns
   that already exist in that worksheet.
3. Uses `value_input_option="RAW"`:
   - User text (ID, HASH, requisites, comments) is stored literally as text
     and formulas (`=...`) are NEVER evaluated.
   - Numeric fields (`Сумма`, `fact_summ`) are passed as numbers (`float`/`int`).
   - Empty fields are written as `""` (never `0` or invented values).
4. `Все заявки` keeps exactly ONE row per `id задачи`.
5. Each confirmed request lives in `Все заявки` and in EXACTLY ONE of the five
   status tabs (`В очереди`, `В работе`, `Отложенные`, `Выполненные`, `Отмененные`).
6. Sync always reads the CURRENT `FinRequest` state from the DB, so out-of-order
   retries can never revert a sheet row to a stale status.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from fin_requests.config import REPO_ROOT, settings
from fin_requests.models import (
    ALL_REQUESTS_SHEET_NAME,
    STATUS_LABELS,
    STATUS_SHEET_NAMES,
    FinRequest,
)
from fin_requests.validation import format_local_dt

log = logging.getLogger("fin.sheets")

# Canonical normalized header -> field extractor
REQUIRED_ID_HEADER = "id задачи"


class SheetsError(RuntimeError):
    """Raised when Google Sheets cannot be reached or required tabs/headers are missing."""


def _norm_header(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower().replace("ё", "е"))


def _numeric_cell(amount_str: str | None) -> int | float | str:
    """Convert a validated decimal string to a numeric cell value, or '' if empty.

    Preserves integers as `int` and fractional numbers as `float`.
    """
    if not amount_str:
        return ""
    s = str(amount_str).strip()
    if not s:
        return ""
    if "." not in s:
        try:
            return int(s)
        except ValueError:
            return s
    try:
        return float(s)
    except ValueError:
        return s


def request_to_field_map(req: FinRequest) -> dict[str, Any]:
    """Map normalized Russian/English column headers to exact cell values."""
    return {
        "id задачи": str(req.id),
        "дата": format_local_dt(req.created_at),
        "фи": str(req.requester_name or ""),
        "тэг баера": str(req.buyer_tag or ""),
        "тег баера": str(req.buyer_tag or ""),
        "метка баера": str(req.buyer_tag or ""),  # existing sheet header alias
        "отдел": str(req.department_name or ""),
        "категория расхода": str(req.category_name or ""),
        "метод": str(req.method_name or ""),
        "сумма": _numeric_cell(req.amount_str),
        "валюта": str(req.currency_code or ""),
        "converted $": "" if req.converted_usd is None else _numeric_cell(req.converted_usd),
        "реквизиты": str(req.requisites or ""),
        "комментарий заявителя": str(req.requester_comment or ""),
        "ответственный": str(req.assignee_name or ""),
        "срочность": str(req.urgency_name or ""),
        # Optional columns if present on status tabs (never added automatically):
        "статус": STATUS_LABELS.get(req.status, req.status),
        "fact_summ": _numeric_cell(req.fact_amount_str),
        "actual_currency": str(req.actual_currency_code or ""),
        "hash": str(req.payment_hash or ""),
        "комментарий выполненной задачи": str(req.completion_comment or ""),
        "причина отмены": str(req.cancel_reason or ""),
        "отбивка старой заявки": "",  # Explicitly left empty per TZ section 6.2
    }


def _col_letter(index_1based: int) -> str:
    result = ""
    n = index_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result = chr(65 + rem) + result
    return result


def build_row_for_headers(headers: list[str], field_map: dict[str, Any]) -> tuple[list[Any], int]:
    """Build a row matching the exact existing header list.

    Returns `(row_values, id_col_index_1based)`. Raises SheetsError if `id задачи`
    column is missing.
    """
    norm_headers = [_norm_header(h) for h in headers]
    if REQUIRED_ID_HEADER not in norm_headers:
        raise SheetsError(f"На листе отсутствует обязательный столбец «id задачи».")
    id_col = norm_headers.index(REQUIRED_ID_HEADER) + 1
    row = [field_map.get(norm_h, "") for norm_h in norm_headers]
    return row, id_col


def _find_matching_rows(worksheet: Any, id_col_1based: int, request_id: str) -> list[int]:
    """Return all 1-based row numbers (>=2) whose ID column equals `request_id`."""
    values = worksheet.col_values(id_col_1based)
    target = str(request_id).strip()
    matches: list[int] = []
    for idx, cell in enumerate(values, start=1):
        if idx == 1:
            continue
        if str(cell or "").strip() == target:
            matches.append(idx)
    return matches


def _upsert_in_worksheet(worksheet: Any, request_id: str, field_map: dict[str, Any]) -> None:
    headers = worksheet.row_values(1)
    row, id_col = build_row_for_headers(headers, field_map)
    matches = _find_matching_rows(worksheet, id_col, request_id)
    if matches:
        # Update the first matching row; delete any accidental duplicates below it.
        target_row = matches[0]
        last_col = _col_letter(len(row))
        worksheet.update(
            range_name=f"A{target_row}:{last_col}{target_row}",
            values=[row],
            value_input_option="RAW",
        )
        for dup_row in reversed(matches[1:]):
            worksheet.delete_rows(dup_row)
    else:
        worksheet.append_row(row, value_input_option="RAW")


def _remove_from_worksheet(worksheet: Any, request_id: str) -> None:
    headers = worksheet.row_values(1)
    norm_headers = [_norm_header(h) for h in headers]
    if REQUIRED_ID_HEADER not in norm_headers:
        return
    id_col = norm_headers.index(REQUIRED_ID_HEADER) + 1
    matches = _find_matching_rows(worksheet, id_col, request_id)
    for row_idx in reversed(matches):
        worksheet.delete_rows(row_idx)


_missing_all_tab_warned = False


def sync_request_to_spreadsheet(spreadsheet: Any, req: FinRequest) -> None:
    """Sync one `FinRequest` into `Все заявки` (if present) and its single current status tab."""
    global _missing_all_tab_warned
    field_map = request_to_field_map(req)
    target_tab_name = STATUS_SHEET_NAMES[req.status]

    all_ws = None
    try:
        all_ws = spreadsheet.worksheet(ALL_REQUESTS_SHEET_NAME)
    except Exception:
        if not _missing_all_tab_warned:
            _missing_all_tab_warned = True
            log.warning(
                "Optional registry tab '%s' not found; syncing only the 5 status tabs until it is created.",
                ALL_REQUESTS_SHEET_NAME,
            )
    if all_ws is not None:
        _upsert_in_worksheet(all_ws, req.id, field_map)

    try:
        target_ws = spreadsheet.worksheet(target_tab_name)
    except Exception as exc:
        raise SheetsError(f"Не найден статусный лист «{target_tab_name}».") from exc
    _upsert_in_worksheet(target_ws, req.id, field_map)

    for status_code, tab_name in STATUS_SHEET_NAMES.items():
        if status_code == req.status:
            continue
        try:
            other_ws = spreadsheet.worksheet(tab_name)
        except Exception:
            log.warning("Status tab '%s' missing while removing %s", tab_name, req.id)
            continue
        _remove_from_worksheet(other_ws, req.id)


class GoogleSheetsClient:
    """Lazy gspread wrapper using the configured service account and spreadsheet."""

    def __init__(self) -> None:
        self._spreadsheet: Any = None

    def is_configured(self) -> bool:
        if not settings.sheet_enabled:
            return False
        if not (settings.sheet_url or settings.sheet_id):
            return False
        return self._creds_path().is_file()

    def _creds_path(self) -> Path:
        p = Path(settings.spreadsheet_creds_file)
        return p if p.is_absolute() else REPO_ROOT / p

    def _open(self) -> Any:
        if self._spreadsheet is not None:
            return self._spreadsheet
        try:
            import gspread
        except ImportError as exc:
            raise SheetsError("Библиотека gspread не установлена.") from exc

        creds = self._creds_path()
        if not creds.is_file():
            raise SheetsError(f"Файл учётных данных Google не найден: {creds.name}")
        try:
            client = gspread.service_account(filename=str(creds))
            if settings.sheet_url:
                self._spreadsheet = client.open_by_url(settings.sheet_url)
            elif settings.sheet_id:
                self._spreadsheet = client.open_by_key(settings.sheet_id)
            else:
                raise SheetsError("Не задан FIN_SHEET_URL или FIN_SHEET_ID.")
        except SheetsError:
            raise
        except Exception as exc:
            self._spreadsheet = None
            raise SheetsError(f"Ошибка подключения к Google Sheets: {exc}") from exc
        return self._spreadsheet

    def sync_request(self, req: FinRequest) -> None:
        if not self.is_configured():
            raise SheetsError(
                "Google Sheets не настроен (проверьте FIN_SHEET_URL/FIN_SHEET_ID и spreadsheet_creds.json)."
            )
        try:
            spreadsheet = self._open()
            sync_request_to_spreadsheet(spreadsheet, req)
        except SheetsError:
            raise
        except Exception as exc:
            # Reset cached handle on transient/auth failures so next retry reconnects cleanly.
            self._spreadsheet = None
            raise SheetsError(f"Ошибка записи в Google Sheets: {exc}") from exc
