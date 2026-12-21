import pytest

from app.services import spend_sheet as ss


@pytest.mark.parametrize("raw,expected", [
    ("2026-12", "2026-12"),
    ("12.2026", "2026-12"),
    ("01.12.2026", "2026-12"),
    ("Декабрь 2026", "2026-12"),
    ("декабря 2026 г.", "2026-12"),
    ("2026 декабрь", "2026-12"),
    ("2026-12-01T10:00:00Z", "2026-12"),
    ("нет месяца", None),
    ("13.2026", None),
])
def test_parse_sheet_month(raw, expected):
    assert ss.parse_sheet_month(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    (300000, 300000),
    ("300000", 300000),
    ("300 000", 300000),
    ("300,000", 300000),
    ("300.000", 300000),
    ("300,000.50", 300000.5),
    ("300.000,50", 300000.5),
    ("$300,000.25", 300000.25),
    ("", None),
    ("#N/A", None),
])
def test_parse_sheet_number(raw, expected):
    assert ss.parse_sheet_number(raw) == expected


def test_spend_from_rows_finds_header_and_current_month_only():
    rows = [
        ["Отчёт по спенду"],
        ["Месяц", "Спенд", "Комиссия", "Спенд итого"],
        ["Ноябрь 2026", "100000", "5000", "105000"],
        ["Декабрь 2026", "280000", "2000", "282000"],
        ["Декабрь 2026", "290000", "1000", "291000"],
    ]
    assert ss.spend_from_rows(rows, "2026-12") == (291000.0, 5)
    assert ss.spend_from_rows(rows, "2026-10") is None
    assert ss.spend_from_rows(rows[:2], "2026-12") is None


class _FakeWorksheet:
    def __init__(self, title, rows):
        self.title = title
        self._rows = rows

    def get_all_values(self, **kwargs):
        return self._rows


class _FakeBook:
    def __init__(self, title, sheets):
        self.title = title
        self._sheets = sheets

    def worksheets(self):
        return self._sheets


class _FakeClient:
    def __init__(self, books):
        self._books = books

    def openall(self):
        return self._books


def test_fetch_spend_scans_sheets_and_formats_evidence(monkeypatch):
    monkeypatch.setattr(ss.settings, "SPEND_SHEET_URL", "")
    monkeypatch.setattr(ss.settings, "SPEND_SHEET_ID", "")
    monkeypatch.setattr(ss.settings, "SPEND_SHEET_TAB", "")
    client = _FakeClient([
        _FakeBook("Другая", [_FakeWorksheet("Лист1", [["Месяц", "Спенд итого"]])]),
        _FakeBook("Спенд", [_FakeWorksheet("Спенд", [
            ["Месяц", "Спенд", "Комиссия", "Спенд итого"],
            ["Декабрь 2026", "300000", "5000", "305000"],
        ])]),
    ])
    result = ss.fetch_spend_for_month("2026-12", client=client)
    assert result.value == 305000.0 and result.row == 2
    assert result.sheet_title == "Спенд" and result.spreadsheet_title == "Спенд"
    assert "строка 2" in result.evidence() and "Спенд итого" in result.evidence()


def test_fetch_spend_reports_missing_month(monkeypatch):
    monkeypatch.setattr(ss.settings, "SPEND_SHEET_URL", "")
    monkeypatch.setattr(ss.settings, "SPEND_SHEET_ID", "")
    monkeypatch.setattr(ss.settings, "SPEND_SHEET_TAB", "")
    client = _FakeClient([_FakeBook("Спенд", [_FakeWorksheet("Лист1", [
        ["Месяц", "Спенд итого"], ["Ноябрь 2026", "100"],
    ])])])
    with pytest.raises(ss.SheetError, match="2026-12"):
        ss.fetch_spend_for_month("2026-12", client=client)
