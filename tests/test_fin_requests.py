"""Comprehensive pytest suite covering TZ section 9 MVP acceptance criteria."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from fin_requests.adapters.sheets import (
    SheetsError,
    sync_request_to_spreadsheet,
)
from fin_requests.db import FinBase
from fin_requests.models import (
    ALL_REQUESTS_SHEET_NAME,
    STATUS_CANCELED,
    STATUS_COMPLETED,
    STATUS_IN_PROGRESS,
    STATUS_POSTPONED,
    STATUS_QUEUED,
    STATUS_SHEET_NAMES,
    FinAuditLog,
    FinOutbox,
    FinRequest,
)
from fin_requests.seed import seed_initial_data
from fin_requests.service import (
    ConflictError,
    DuplicateHashError,
    ForbiddenError,
    UnauthorizedError,
    admin_create_category,
    admin_create_currency,
    admin_create_department,
    admin_create_method,
    admin_create_urgency,
    admin_create_user,
    admin_delete_department,
    admin_update_user,
    NotFoundError,
    cancel_request,
    require_fin_handler,
    complete_request,
    confirm_request,
    enqueue_due_postpone_reminders,
    get_audit_history,
    list_queue,
    postpone_request,
    reassign_request,
    resume_request,
    return_to_queue,
    take_in_work,
)
from fin_requests.validation import ValidationError, parse_amount, redact_sensitive, today_local
from fin_requests.worker import process_outbox_once

EXACT_HEADERS = [
    "id задачи",
    "Дата",
    "ФИ",
    "Тэг баера",
    "Отдел",
    "Категория расхода",
    "Метод",
    "Сумма",
    "Валюта",
    "Converted $",
    "Реквизиты",
    "Комментарий заявителя",
    "Ответственный",
    "Срочность",
]


class FakeWorksheet:
    def __init__(self, title: str, headers: list[str]):
        self.title = title
        self.rows: list[list[Any]] = [list(headers)]
        self.last_input_option: str | None = None

    def row_values(self, row_num: int) -> list[Any]:
        idx = row_num - 1
        return list(self.rows[idx]) if 0 <= idx < len(self.rows) else []

    def col_values(self, col_num: int) -> list[Any]:
        idx = col_num - 1
        return [r[idx] if idx < len(r) else "" for r in self.rows]

    def update(self, range_name: str, values: list[list[Any]], value_input_option: str = "RAW") -> None:
        self.last_input_option = value_input_option
        # Parse starting row from e.g. "A2:N2"
        start_part = range_name.split(":")[0]
        row_num = int("".join(ch for ch in start_part if ch.isdigit()))
        self.rows[row_num - 1] = list(values[0])

    def append_row(self, values: list[Any], value_input_option: str = "RAW") -> None:
        self.last_input_option = value_input_option
        self.rows.append(list(values))

    def delete_rows(self, row_num: int) -> None:
        self.rows.pop(row_num - 1)


class FakeSpreadsheet:
    def __init__(self, extra_status_cols: dict[str, list[str]] | None = None):
        extras = extra_status_cols or {}
        self.sheets: dict[str, FakeWorksheet] = {
            ALL_REQUESTS_SHEET_NAME: FakeWorksheet(ALL_REQUESTS_SHEET_NAME, EXACT_HEADERS)
        }
        for tab_name in STATUS_SHEET_NAMES.values():
            cols = list(EXACT_HEADERS) + list(extras.get(tab_name, []))
            self.sheets[tab_name] = FakeWorksheet(tab_name, cols)

    def worksheet(self, name: str) -> FakeWorksheet:
        if name not in self.sheets:
            raise KeyError(name)
        return self.sheets[name]

    def sync_request(self, req: FinRequest) -> None:
        sync_request_to_spreadsheet(self, req)


@pytest.fixture()
def env(monkeypatch):
    from fin_requests import privileged_users
    from fin_requests.models import FinUser

    monkeypatch.setattr(
        privileged_users,
        "PRIVILEGED_USERS",
        {
            "admin": [{"name": "Main Admin", "tg_id": "1001", "slack_id": None}],
            "cfo": [{"name": "Main CFO", "tg_id": "1002", "slack_id": None}],
            "fin_worker": [
                {"name": "Oleg Fin", "tg_id": "3001", "slack_id": None},
                {"name": "Olga Fin", "tg_id": "3002", "slack_id": None},
                {"name": "Dual Fin", "tg_id": "3003", "slack_id": "U01234DUAL"},
            ],
        },
    )
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    FinBase.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with Session() as db:
        seed_initial_data(db, include_starter_dicts=False)

        admin = db.scalar(select(FinUser).where(FinUser.tg_user_id == "1001"))
        cfo = db.scalar(select(FinUser).where(FinUser.tg_user_id == "1002"))
        fin1 = db.scalar(select(FinUser).where(FinUser.tg_user_id == "3001"))
        fin2 = db.scalar(select(FinUser).where(FinUser.tg_user_id == "3002"))
        fin_dual = db.scalar(select(FinUser).where(FinUser.tg_user_id == "3003"))

        dept = admin_create_department(db, "telegram", "1001", "Buying")
        cat = admin_create_category(db, "telegram", "1001", "Accounts")
        met_hash = admin_create_method(db, "telegram", "1001", "USDT TRC-20", requires_hash=True)
        met_bank = admin_create_method(db, "telegram", "1001", "Bank Wire", requires_hash=False)
        cur_usd = admin_create_currency(db, "telegram", "1001", "USD", 2, "US Dollar")
        cur_btc = admin_create_currency(db, "telegram", "1001", "BTC", 8, "Bitcoin")
        urg_norm = admin_create_urgency(db, "telegram", "1001", "Обычная", 10, is_urgent=False)
        urg_high = admin_create_urgency(db, "telegram", "1001", "Срочная", 30, is_urgent=True)

        req_tg = admin_create_user(
            db, "telegram", "1001", full_name="Ivan Buyer", role="requester",
            tg_user_id="2001", department_id=dept.id, buyer_tag="IVN",
        )
        req_sl = admin_create_user(
            db, "telegram", "1001", full_name="Anna Slack", role="requester",
            slack_user_id="U01234ANNA", department_id=dept.id, buyer_tag="ANN",
        )
        for worker in (fin1, fin2, fin_dual):
            worker.department_id = dept.id
        db.commit()

        yield {
            "Session": Session,
            "db": db,
            "dept": dept,
            "cat": cat,
            "met_hash": met_hash,
            "met_bank": met_bank,
            "cur_usd": cur_usd,
            "cur_btc": cur_btc,
            "urg_norm": urg_norm,
            "urg_high": urg_high,
            "req_tg": req_tg,
            "req_sl": req_sl,
            "fin1": fin1,
            "fin2": fin2,
            "fin_dual": fin_dual,
            "admin": admin,
            "cfo": cfo,
        }


def _sample_payload(env, **overrides):
    data = {
        "department_id": env["dept"].id,
        "category_id": env["cat"].id,
        "method_id": env["met_hash"].id,
        "currency_code": "USD",
        "amount_raw": "150.25",
        "urgency_id": env["urg_norm"].id,
        "requisites": "TAbc123Wallet",
        "requester_comment": "Оплата прокси за декабрь",
    }
    data.update(overrides)
    return data


def test_amount_validation_no_rounding():
    s, d = parse_amount("1500,50", 2)
    assert s == "1500.50"
    assert d == Decimal("1500.50")

    with pytest.raises(ValidationError):
        parse_amount("10.123", 2)  # must NOT silently round!
    with pytest.raises(ValidationError):
        parse_amount("0", 2)
    with pytest.raises(ValidationError):
        parse_amount("-5", 2)
    with pytest.raises(ValidationError):
        parse_amount("abc", 2)

    s_btc, _ = parse_amount("0.00001234", 8)
    assert s_btc == "0.00001234"


def test_cfo_has_admin_permissions(env):
    db = env["db"]
    new_cat = admin_create_category(db, "telegram", "1002", "Marketing CFO")
    assert new_cat.name == "Marketing CFO"
    new_dept = admin_create_department(db, "telegram", "1002", "Analytics CFO")
    assert new_dept.name == "Analytics CFO"


def test_ac01_ac03_create_from_tg_and_slack_with_idempotency(env):
    db = env["db"]
    req1, created1 = confirm_request(
        db, platform="telegram", external_user_id="2001", chat_id="2001",
        payload=_sample_payload(env), idempotency_key="tg:2001:d1:v1",
    )
    req1_dup, created1_dup = confirm_request(
        db, platform="telegram", external_user_id="2001", chat_id="2001",
        payload=_sample_payload(env), idempotency_key="tg:2001:d1:v1",
    )
    assert created1 is True
    assert created1_dup is False
    assert req1.id == req1_dup.id
    assert req1.status == STATUS_QUEUED
    assert req1.buyer_tag == "IVN"
    assert req1.converted_usd is None

    req2, created2 = confirm_request(
        db, platform="slack", external_user_id="U01234ANNA", chat_id="D001",
        payload=_sample_payload(env, amount_raw="99.9", urgency_id=env["urg_high"].id),
        idempotency_key="sl:U01234ANNA:d2:v1",
    )
    assert created2 is True
    assert req2.id != req1.id
    assert req2.source_platform == "slack"
    assert req2.buyer_tag == "ANN"

    # Priority sorting: urgent request comes first
    queue = list_queue(db, status=STATUS_QUEUED)
    assert [r.id for r in queue] == [req2.id, req1.id]


def test_ac03_atomic_take_in_work_prevents_double_claim(env):
    db = env["db"]
    req, _ = confirm_request(
        db, platform="telegram", external_user_id="2001", chat_id="2001",
        payload=_sample_payload(env), idempotency_key="k-race",
    )
    taken = take_in_work(db, platform="telegram", external_user_id="3001", request_id=req.id, expected_version=req.version)
    assert taken.status == STATUS_IN_PROGRESS
    assert taken.assignee_name == "Oleg Fin"

    with pytest.raises(ConflictError):
        take_in_work(db, platform="telegram", external_user_id="3002", request_id=req.id, expected_version=req.version)


def test_ac04_security_blocks_unauthorized_slack_fin_and_revoked_users(env):
    db = env["db"]
    req, _ = confirm_request(
        db, platform="telegram", external_user_id="2001", chat_id="2001",
        payload=_sample_payload(env), idempotency_key="k-sec",
    )

    # Unauthorized user blocked
    with pytest.raises(UnauthorizedError):
        confirm_request(
            db, platform="telegram", external_user_id="999999", chat_id="999999",
            payload=_sample_payload(env), idempotency_key="k-unauth",
        )

    # Requester cannot take/cancel requests
    with pytest.raises(ForbiddenError):
        take_in_work(db, platform="telegram", external_user_id="2001", request_id=req.id)

    # Fin worker CANNOT perform financial actions via Slack (server-side guard!)
    with pytest.raises(ForbiddenError):
        take_in_work(db, platform="slack", external_user_id="U01234DUAL", request_id=req.id)

    # Revoking access blocks user immediately in Slack and TG
    admin_update_user(db, "telegram", "1001", env["req_sl"].id, is_active=False)
    with pytest.raises(UnauthorizedError):
        confirm_request(
            db, platform="slack", external_user_id="U01234ANNA", chat_id="D001",
            payload=_sample_payload(env), idempotency_key="k-revoked",
        )


def test_ac05_ac06_ac07_full_lifecycle_postpone_resume_return_complete(env):
    db = env["db"]
    req, _ = confirm_request(
        db, platform="telegram", external_user_id="2001", chat_id="2001",
        payload=_sample_payload(env, amount_raw="100.00"), idempotency_key="k-life",
    )

    # Postpone requires reason and valid non-past date
    with pytest.raises(ValidationError):
        postpone_request(db, platform="telegram", external_user_id="3001", request_id=req.id, reason="", return_date_raw=today_local().isoformat())
    with pytest.raises(ValidationError):
        postpone_request(db, platform="telegram", external_user_id="3001", request_id=req.id, reason="Ждём инвойс", return_date_raw=(today_local() - timedelta(days=1)).isoformat())

    p = postpone_request(db, platform="telegram", external_user_id="3001", request_id=req.id,
                         reason="Ждём счёт", return_date_raw=today_local().isoformat())
    assert p.status == STATUS_POSTPONED

    # Postpone reminder enqueued without auto-requeueing!
    reminded = enqueue_due_postpone_reminders(db)
    assert reminded == 1
    assert db.get(FinRequest, req.id).status == STATUS_POSTPONED

    resumed = resume_request(db, platform="telegram", external_user_id="3001", request_id=req.id)
    assert resumed.status == STATUS_IN_PROGRESS

    reassigned = reassign_request(
        db, platform="telegram", external_user_id="3001", request_id=req.id,
        new_assignee_user_id=env["fin2"].id, reason="Передал коллеге",
    )
    assert reassigned.assignee_name == "Olga Fin"

    back = return_to_queue(db, platform="telegram", external_user_id="3002", request_id=req.id, reason="Нет доступа")
    assert back.status == STATUS_QUEUED
    assert back.assignee_user_id is None

    take_in_work(db, platform="telegram", external_user_id="3001", request_id=req.id)

    # Completion requires HASH for USDT method
    with pytest.raises(ValidationError):
        complete_request(
            db, platform="telegram", external_user_id="3001", request_id=req.id,
            payload={"fact_amount_raw": "100.00", "actual_currency_code": "USD", "payment_hash": "", "completion_comment": "Оплачено"},
        )

    # Amount mismatch requires diff reason
    with pytest.raises(ValidationError):
        complete_request(
            db, platform="telegram", external_user_id="3001", request_id=req.id,
            payload={"fact_amount_raw": "102.00", "actual_currency_code": "USD", "payment_hash": "0xHASH1", "completion_comment": "Комиссия сети"},
        )

    closed = complete_request(
        db, platform="telegram", external_user_id="3001", request_id=req.id,
        payload={
            "fact_amount_raw": "102.00",
            "actual_currency_code": "USD",
            "amount_diff_reason": "Комиссия сети $2",
            "payment_hash": "0xHASH1",
            "completion_comment": "Оплачено успешно",
        },
    )
    assert closed.status == STATUS_COMPLETED
    assert closed.fact_amount_str == "102.00"
    assert closed.amount_str == "100.00"  # original requested amount unchanged!

    # Terminal status blocks cancel and re-close
    with pytest.raises(ConflictError):
        cancel_request(db, platform="telegram", external_user_id="3001", request_id=req.id, reason="Oops")
    with pytest.raises(ConflictError):
        complete_request(
            db, platform="telegram", external_user_id="3001", request_id=req.id,
            payload={"fact_amount_raw": "102.00", "actual_currency_code": "USD", "amount_diff_reason": "x", "payment_hash": "0xHASH1", "completion_comment": "x"},
        )

    # Audit log tracks full history
    history = get_audit_history(db, req.id)
    actions = [h.action for h in history]
    assert "create_request" in actions
    assert "postpone" in actions
    assert "resume" in actions
    assert "reassign" in actions
    assert "return_to_queue" in actions
    assert "take_in_work" in actions
    assert "complete" in actions


def test_duplicate_hash_warns_before_closing(env):
    db = env["db"]
    r1, _ = confirm_request(db, platform="telegram", external_user_id="2001", chat_id="2001",
                            payload=_sample_payload(env), idempotency_key="dup1")
    take_in_work(db, platform="telegram", external_user_id="3001", request_id=r1.id)
    complete_request(db, platform="telegram", external_user_id="3001", request_id=r1.id,
                     payload={"fact_amount_raw": "150.25", "actual_currency_code": "USD", "payment_hash": "TX_SAME", "completion_comment": "done"})

    r2, _ = confirm_request(db, platform="telegram", external_user_id="2001", chat_id="2001",
                            payload=_sample_payload(env), idempotency_key="dup2")
    take_in_work(db, platform="telegram", external_user_id="3001", request_id=r2.id)

    with pytest.raises(DuplicateHashError):
        complete_request(db, platform="telegram", external_user_id="3001", request_id=r2.id,
                         payload={"fact_amount_raw": "150.25", "actual_currency_code": "USD", "payment_hash": "TX_SAME", "completion_comment": "done"})

    closed2 = complete_request(db, platform="telegram", external_user_id="3001", request_id=r2.id,
                               payload={"fact_amount_raw": "150.25", "actual_currency_code": "USD", "payment_hash": "TX_SAME", "completion_comment": "done"},
                               confirm_duplicate_hash=True)
    assert closed2.status == STATUS_COMPLETED


def test_ac05_ac09_ac10_google_sheets_sync_and_outbox_retry(env):
    db = env["db"]
    Session = env["Session"]
    sheet = FakeSpreadsheet(extra_status_cols={
        "Выполненные": ["fact_summ", "HASH", "Комментарий выполненной задачи", "отбивка старой заявки"],
        "Отмененные": ["Причина отмены"],
    })

    class StubTG:
        def __init__(self):
            self.completed = []
            self.new_fin = []
            self.alerts = []

        def send_new_request_to_fin(self, _db, req):
            self.new_fin.append(req.id)

        def refresh_request_cards(self, _db, _req):
            pass

        def notify_requester(self, _db, req, event_kind, _payload):
            if event_kind == "completed":
                self.completed.append(req.id)

        def send_postpone_reminder(self, _db, _req):
            pass

        def send_admin_alert(self, _db, title, req=None, details=""):
            self.alerts.append((title, req.id if req else None, details))

    tg = StubTG()
    req, _ = confirm_request(
        db, platform="telegram", external_user_id="2001", chat_id="2001",
        payload=_sample_payload(env, requisites="=SUM(1,2)"),  # formula injection test
        idempotency_key="k-sheet",
    )

    # Simulate Sheets outage first — DB state MUST stay intact!
    class FailingSheets:
        def sync_request(self, _req):
            raise SheetsError("Sheets API 503")

    process_outbox_once(sheets_client=FailingSheets(), tg_adapter=tg, session_factory=Session)
    pending = list(db.scalars(select(FinOutbox).where(FinOutbox.kind == "sheet_sync", FinOutbox.status == "pending")))
    assert len(pending) == 1
    assert pending[0].attempts == 1
    assert db.get(FinRequest, req.id).status == STATUS_QUEUED

    # Force next_run_at due and transition request to IN_PROGRESS -> COMPLETED before sync recovers!
    pending[0].next_run_at = "2000-01-01T00:00:00+00:00"
    db.commit()
    take_in_work(db, platform="telegram", external_user_id="3001", request_id=req.id)
    complete_request(
        db, platform="telegram", external_user_id="3001", request_id=req.id,
        payload={"fact_amount_raw": "150.25", "actual_currency_code": "USD", "payment_hash": "HASH999", "completion_comment": "Готово"},
    )

    # Now Sheets recovers — ALL sync jobs run with CURRENT state (never reverts to QUEUED!)
    process_outbox_once(sheets_client=sheet, tg_adapter=tg, session_factory=Session)

    all_rows = sheet.sheets[ALL_REQUESTS_SHEET_NAME].rows
    assert all_rows[0] == EXACT_HEADERS  # headers NEVER modified
    assert len(all_rows) == 2            # 1 header + 1 row for FIN-0001
    assert all_rows[1][0] == req.id
    assert all_rows[1][3] == "IVN"       # Тэг баера
    assert all_rows[1][7] == 150.25      # numeric Сумма
    assert all_rows[1][9] == ""          # Converted $ intentionally blank
    assert all_rows[1][10] == "=SUM(1,2)"
    assert sheet.sheets[ALL_REQUESTS_SHEET_NAME].last_input_option == "RAW"

    # Exactly ONE status tab holds this ID: Выполненные!
    for code, tab_name in STATUS_SHEET_NAMES.items():
        ids = [r[0] for r in sheet.sheets[tab_name].rows[1:]]
        if code == STATUS_COMPLETED:
            assert ids == [req.id]
            row = sheet.sheets[tab_name].rows[1]
            assert row[14] == 150.25     # fact_summ
            assert row[15] == "HASH999"  # HASH
            assert row[16] == "Готово"   # Комментарий выполненной задачи
            assert row[17] == ""         # отбивка старой заявки stays empty
        else:
            assert ids == []

    assert req.id in tg.completed


def test_cancel_flow_and_redaction(env):
    db = env["db"]
    req, _ = confirm_request(
        db, platform="telegram", external_user_id="2001", chat_id="2001",
        payload=_sample_payload(env, requisites="4111-SECRET-CARD-9999"),
        idempotency_key="k-cancel",
    )
    canceled = cancel_request(db, platform="telegram", external_user_id="3001", request_id=req.id, reason="Дубликат")
    assert canceled.status == STATUS_CANCELED
    assert canceled.cancel_reason == "Дубликат"
    assert "SECRET" not in redact_sensitive("4111-SECRET-CARD-9999")
    assert "SECRET" not in str(db.scalars(select(FinAuditLog)).all()[0].details_json)


def test_five_status_tabs_only_without_all_requests_tab(env):
    db = env["db"]
    sheet = FakeSpreadsheet()
    del sheet.sheets[ALL_REQUESTS_SHEET_NAME]  # simulate spreadsheet with ONLY the 5 status tabs

    req, _ = confirm_request(
        db, platform="telegram", external_user_id="2001", chat_id="2001",
        payload=_sample_payload(env), idempotency_key="k-five-tabs",
    )
    sheet.sync_request(req)
    assert [r[0] for r in sheet.sheets["В очереди"].rows[1:]] == [req.id]

    taken = take_in_work(db, platform="telegram", external_user_id="3001", request_id=req.id)
    sheet.sync_request(taken)
    assert sheet.sheets["В очереди"].rows[1:] == []
    assert [r[0] for r in sheet.sheets["В работе"].rows[1:]] == [req.id]


def test_seed_handles_overlapping_and_duplicate_admin_cfo_ids(monkeypatch):
    from fin_requests import privileged_users, seed
    from fin_requests.models import FinUser

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    FinBase.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    monkeypatch.setattr(
        privileged_users,
        "PRIVILEGED_USERS",
        {
            "admin": [
                {"name": "Admin One", "tg_id": "999", "slack_id": "UADMIN1"},
                {"name": "Admin Two", "tg_id": "888", "slack_id": None},
                {"name": "Admin One Dup", "tg_id": "999", "slack_id": None},
            ],
            "cfo": [
                {"name": "Overlap CFO", "tg_id": "888", "slack_id": None},
                {"name": "Real CFO", "tg_id": "777", "slack_id": "UCFO1"},
                {"name": "Dup CFO", "tg_id": "777", "slack_id": None},
            ],
            "fin_worker": [],
        },
    )

    with Session() as db:
        seed.seed_initial_data(db, include_starter_dicts=False)
        users = {u.tg_user_id: (u.full_name, u.slack_user_id, u.role) for u in db.scalars(select(FinUser)).all()}
        assert users == {
            "999": ("Admin One", "UADMIN1", "admin"),
            "888": ("Admin Two", None, "admin"),
            "777": ("Real CFO", "UCFO1", "cfo"),
        }


def test_seed_fin_workers_from_py_respects_role_priority(monkeypatch):
    from fin_requests import privileged_users, seed
    from fin_requests.models import FinUser

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    FinBase.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    monkeypatch.setattr(
        privileged_users,
        "PRIVILEGED_USERS",
        {
            "admin": [{"name": "A", "tg_id": "100", "slack_id": "UA"}],
            "cfo": [{"name": "C", "tg_id": "200", "slack_id": "UC"}],
            "fin_worker": [
                {"name": "Overlap A", "tg_id": "100", "slack_id": None},
                {"name": "Overlap C", "tg_id": "200", "slack_id": None},
                {"name": "Worker TG", "tg_id": "300", "slack_id": None},
                {"name": "Worker TG Dup", "tg_id": "300", "slack_id": None},
                {"name": "Worker Slack", "tg_id": None, "slack_id": "UWORKER1"},
                {"name": "Worker Slack Dup", "tg_id": None, "slack_id": "UWORKER1"},
            ],
        },
    )

    with Session() as db:
        seed.seed_initial_data(db, include_starter_dicts=False)
        by_tg = {u.tg_user_id: u.role for u in db.scalars(select(FinUser)).all() if u.tg_user_id}
        by_slack = {u.slack_user_id: u.role for u in db.scalars(select(FinUser)).all() if u.slack_user_id}
        assert by_tg == {"100": "admin", "200": "cfo", "300": "fin_worker"}
        assert by_slack == {"UA": "admin", "UC": "cfo", "UWORKER1": "fin_worker"}


def test_admin_create_user_rejects_privileged_roles_and_ids(env):
    db = env["db"]
    with pytest.raises(ValidationError):
        admin_create_user(
            db, "telegram", "1001", full_name="Should Fail Admin", role="admin",
            tg_user_id="4001",
        )
    with pytest.raises(ValidationError):
        admin_create_user(
            db, "telegram", "1001", full_name="Should Fail CFO", role="cfo",
            tg_user_id="4002",
        )
    with pytest.raises(ValidationError):
        admin_create_user(
            db, "telegram", "1001", full_name="Should Fail Worker", role="fin_worker",
            tg_user_id="4003",
        )
    with pytest.raises(ValidationError):
        admin_create_user(
            db, "telegram", "1001", full_name="Shadow Worker", role="requester",
            tg_user_id="3001",
        )


def test_admin_update_user_rejects_role_change(env):
    db = env["db"]
    with pytest.raises(ValidationError):
        admin_update_user(db, "telegram", "1001", env["req_tg"].id, role="fin_worker")
    db.refresh(env["req_tg"])
    assert env["req_tg"].role == "requester"


def test_seed_demotes_privileged_users_missing_from_py(monkeypatch):
    from fin_requests import privileged_users, seed
    from fin_requests.models import FinUser

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    FinBase.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    monkeypatch.setattr(
        privileged_users,
        "PRIVILEGED_USERS",
        {
            "admin": [],
            "cfo": [],
            "fin_worker": [
                {"name": "Keep TG Worker", "tg_id": "3001", "slack_id": None},
                {"name": "Keep Slack Worker", "tg_id": None, "slack_id": "UKEEP"},
            ],
        },
    )

    with Session() as db:
        leftover_w = FinUser(full_name="Old Bot Worker", tg_user_id="3999", role="fin_worker", is_active=True)
        leftover_a = FinUser(full_name="Old Admin", tg_user_id="1999", role="admin", is_active=True)
        keep_tg = FinUser(full_name="Old Name TG", tg_user_id="3001", role="fin_worker", is_active=True)
        keep_slack = FinUser(full_name="Old Name Slack", slack_user_id="UKEEP", role="fin_worker", is_active=True)
        db.add_all([leftover_w, leftover_a, keep_tg, keep_slack])
        db.commit()

        seed.seed_initial_data(db, include_starter_dicts=False)
        db.refresh(leftover_w)
        db.refresh(leftover_a)
        db.refresh(keep_tg)
        db.refresh(keep_slack)
        assert leftover_w.role == "requester"
        assert leftover_a.role == "requester"
        assert keep_tg.role == "fin_worker"
        assert keep_tg.full_name == "Keep TG Worker"
        assert keep_slack.role == "fin_worker"
        assert keep_slack.full_name == "Keep Slack Worker"


def test_runtime_rejects_privileged_user_missing_from_py(env, monkeypatch):
    from fin_requests import privileged_users
    from fin_requests.service import require_admin

    db = env["db"]
    monkeypatch.setattr(privileged_users, "PRIVILEGED_USERS", {"admin": [], "cfo": [], "fin_worker": []})
    with pytest.raises(ForbiddenError):
        require_fin_handler(db, "telegram", "3001")
    with pytest.raises(ForbiddenError):
        require_admin(db, "telegram", "1001")
    req, _ = confirm_request(
        db, platform="telegram", external_user_id="2001", chat_id="2001",
        payload=_sample_payload(env), idempotency_key="k-py-worker",
    )
    with pytest.raises(ForbiddenError):
        take_in_work(db, platform="telegram", external_user_id="3001", request_id=req.id)


def test_privileged_users_cannot_be_edited_or_blocked_via_bot(env):
    db = env["db"]
    for user_key in ("admin", "cfo", "fin1"):
        u = env[user_key]
        with pytest.raises(ValidationError):
            admin_update_user(db, "telegram", "1001", u.id, full_name="Hacked")
        with pytest.raises(ValidationError):
            admin_update_user(db, "telegram", "1001", u.id, buyer_tag="XXX")
        with pytest.raises(ValidationError):
            admin_update_user(db, "telegram", "1001", u.id, tg_user_id="999999")
        with pytest.raises(ValidationError):
            admin_update_user(db, "telegram", "1001", u.id, slack_user_id="U999999")
        with pytest.raises(ValidationError):
            admin_update_user(db, "telegram", "1001", u.id, is_active=False)
        with pytest.raises(ValidationError):
            admin_update_user(db, "telegram", "1001", u.id, role="requester")

    # Department (including Finance) CAN be assigned and cleared for admin/cfo/fin_worker
    fin_dept = admin_create_department(db, "telegram", "1001", "Финансовый отдел")
    for user_key in ("admin", "cfo", "fin1"):
        u = env[user_key]
        updated = admin_update_user(db, "telegram", "1001", u.id, department_id=fin_dept.id)
        assert updated.department_id == fin_dept.id
        cleared = admin_update_user(db, "telegram", "1001", u.id, clear_department=True)
        assert cleared.department_id is None
        reassigned = admin_update_user(db, "telegram", "1001", u.id, department_id=env["dept"].id)
        assert reassigned.department_id == env["dept"].id

    # Combined locked + department edit is still rejected
    with pytest.raises(ValidationError):
        admin_update_user(db, "telegram", "1001", env["admin"].id, full_name="Hacked", department_id=env["dept"].id)


def test_requester_cannot_be_assigned_to_finance_department(env):
    from fin_requests.service import list_departments_for_requester, set_own_department

    db = env["db"]
    fin_dept_ru = admin_create_department(db, "telegram", "1001", "Финансовый отдел")
    fin_dept_en = admin_create_department(db, "telegram", "1001", "Finance")

    allowed = [d.name for d in list_departments_for_requester(db)]
    assert "Buying" in allowed
    assert "Финансовый отдел" not in allowed
    assert "Finance" not in allowed

    for bad_dept in (fin_dept_ru, fin_dept_en):
        with pytest.raises(ValidationError):
            admin_create_user(
                db, "telegram", "1001", full_name="Bad Req", role="requester",
                tg_user_id="4444", department_id=bad_dept.id,
            )
        with pytest.raises(ValidationError):
            admin_update_user(db, "telegram", "1001", env["req_tg"].id, department_id=bad_dept.id)
        with pytest.raises(ValidationError):
            set_own_department(db, "telegram", "2001", bad_dept.id)


def test_worker_routing_toggle_controls_notifications_claim_and_reassign(env):
    from fin_requests.service import (
        admin_set_worker_routing,
        admin_toggle_worker_routing,
        get_request_recipients,
        is_worker_receiving_requests,
        list_regular_fin_workers,
    )

    db = env["db"]
    fin1 = env["fin1"]
    fin2 = env["fin2"]

    # Default: all regular fin_workers receive requests
    pairs = {u.id: enabled for u, enabled in list_regular_fin_workers(db)}
    assert pairs[fin1.id] is True
    assert pairs[fin2.id] is True
    recipient_ids = {u.id for u in get_request_recipients(db)}
    assert {env["admin"].id, env["cfo"].id, fin1.id, fin2.id}.issubset(recipient_ids)

    # Regular fin_worker and requester cannot toggle routing
    with pytest.raises(ForbiddenError):
        admin_toggle_worker_routing(db, "telegram", "3001", fin2.id)
    with pytest.raises(ForbiddenError):
        admin_toggle_worker_routing(db, "telegram", "2001", fin2.id)

    # Cannot toggle requester
    with pytest.raises(ValidationError):
        admin_set_worker_routing(db, "telegram", "1001", env["req_tg"].id, receives_requests=False)

    # Admin and CFO CAN toggle request notifications for themselves (and each other)
    from fin_requests.service import get_active_admins, list_routable_handlers

    routable = {u.id: enabled for u, enabled in list_routable_handlers(db)}
    assert {env["admin"].id, env["cfo"].id, fin1.id, fin2.id}.issubset(routable)

    _, admin_state = admin_toggle_worker_routing(db, "telegram", "1001", env["admin"].id)
    assert admin_state is False
    assert env["admin"].id not in {u.id for u in get_request_recipients(db)}
    assert is_worker_receiving_requests(db, env["admin"]) is False
    # System alerts still reach active admin/cfo
    assert env["admin"].id in {u.id for u in get_active_admins(db)}

    _, cfo_state = admin_toggle_worker_routing(db, "telegram", "1002", env["cfo"].id)
    assert cfo_state is False
    assert env["cfo"].id not in {u.id for u in get_request_recipients(db)}
    assert env["cfo"].id in {u.id for u in get_active_admins(db)}

    # Admin/CFO with notifications disabled can still manually take requests as supervisors,
    # but cannot be pushed requests via reassignment
    req_sup, _ = confirm_request(
        db, platform="telegram", external_user_id="2001", chat_id="2001",
        payload=_sample_payload(env), idempotency_key="k-route-sup",
    )
    taken_sup = take_in_work(db, platform="telegram", external_user_id="1001", request_id=req_sup.id)
    assert taken_sup.assignee_user_id == env["admin"].id
    with pytest.raises(ValidationError):
        reassign_request(
            db, platform="telegram", external_user_id="1001", request_id=req_sup.id,
            new_assignee_user_id=env["cfo"].id, reason="Передать CFO",
        )

    # Admin re-enables both admin and cfo -> back in notification recipients
    assert admin_toggle_worker_routing(db, "telegram", "1001", env["admin"].id)[1] is True
    assert admin_toggle_worker_routing(db, "telegram", "1002", env["cfo"].id)[1] is True
    assert {env["admin"].id, env["cfo"].id}.issubset({u.id for u in get_request_recipients(db)})

    # CFO disables fin1
    target, state = admin_toggle_worker_routing(db, "telegram", "1002", fin1.id)
    assert target.id == fin1.id
    assert state is False
    assert is_worker_receiving_requests(db, fin1) is False
    assert fin1.id not in {u.id for u in get_request_recipients(db)}
    assert fin2.id in {u.id for u in get_request_recipients(db)}

    # Both TG- and Slack-originated requests exclude disabled fin1
    req_tg, _ = confirm_request(
        db, platform="telegram", external_user_id="2001", chat_id="2001",
        payload=_sample_payload(env), idempotency_key="k-route-tg",
    )
    req_sl, _ = confirm_request(
        db, platform="slack", external_user_id="U01234ANNA", chat_id="D001",
        payload=_sample_payload(env), idempotency_key="k-route-sl",
    )

    # Disabled fin1 cannot take requests
    with pytest.raises(ForbiddenError):
        take_in_work(db, platform="telegram", external_user_id="3001", request_id=req_tg.id)
    with pytest.raises(ForbiddenError):
        take_in_work(db, platform="telegram", external_user_id="3001", request_id=req_sl.id)

    # Enabled fin2 can take the Slack request, but cannot reassign it to disabled fin1
    take_in_work(db, platform="telegram", external_user_id="3002", request_id=req_sl.id)
    with pytest.raises(ValidationError):
        reassign_request(
            db, platform="telegram", external_user_id="3002", request_id=req_sl.id,
            new_assignee_user_id=fin1.id, reason="Передать",
        )

    # Admin re-enables fin1 -> immediately back in loop
    _, state2 = admin_toggle_worker_routing(db, "telegram", "1001", fin1.id)
    assert state2 is True
    assert fin1.id in {u.id for u in get_request_recipients(db)}
    taken = take_in_work(db, platform="telegram", external_user_id="3001", request_id=req_tg.id)
    assert taken.assignee_user_id == fin1.id

    # Audit log recorded all toggles (admin off, cfo off, admin on, cfo on, fin1 off, fin1 on)
    toggles = [
        h for h in db.scalars(select(FinAuditLog).where(FinAuditLog.action == "admin_set_worker_routing"))
    ]
    assert [t.details_json["receives_requests"] for t in toggles] == [False, False, True, True, False, True]


def test_admin_delete_user_hard_deletes_requester_and_protects_history_and_privileged(env):
    from fin_requests.models import FinDraft, FinUser
    from fin_requests.service import admin_delete_user, save_draft

    db = env["db"]

    # Non-privileged cannot delete
    with pytest.raises(ForbiddenError):
        admin_delete_user(db, "telegram", "3001", env["req_sl"].id)
    with pytest.raises(ForbiddenError):
        admin_delete_user(db, "telegram", "2001", env["req_sl"].id)

    # Privileged users cannot be deleted
    for key in ("admin", "cfo", "fin1"):
        with pytest.raises(ValidationError):
            admin_delete_user(db, "telegram", "1001", env[key].id)

    # Requester WITH historical requests cannot be hard-deleted
    confirm_request(
        db, platform="telegram", external_user_id="2001", chat_id="2001",
        payload=_sample_payload(env), idempotency_key="k-del-hist",
    )
    with pytest.raises(ValidationError):
        admin_delete_user(db, "telegram", "1001", env["req_tg"].id)
    assert db.get(FinUser, env["req_tg"].id) is not None

    # Requester WITHOUT requests IS completely removed (including drafts), by CFO or Admin
    save_draft(db, "slack", "U01234ANNA", kind="create", step="amount", payload={})
    deleted = admin_delete_user(db, "telegram", "1002", env["req_sl"].id)
    assert deleted["full_name"] == "Anna Slack"
    assert db.get(FinUser, env["req_sl"].id) is None
    assert db.scalars(select(FinDraft).where(FinDraft.external_user_id == "U01234ANNA")).all() == []
    with pytest.raises(UnauthorizedError):
        confirm_request(
            db, platform="slack", external_user_id="U01234ANNA", chat_id="D001",
            payload=_sample_payload(env), idempotency_key="k-after-del",
        )
    audit = list(db.scalars(select(FinAuditLog).where(FinAuditLog.action == "admin_delete_user")))
    assert len(audit) == 1
    assert audit[0].details_json["slack_user_id"] == "U01234ANNA"


def test_requester_department_locked_after_initial_choice_and_not_editable_in_form(env):
    from fin_requests.service import set_own_department

    db = env["db"]
    dept2 = admin_create_department(db, "telegram", "1001", "Marketing")

    # Admin adds requester with no department ("choose on first entry")
    new_req = admin_create_user(
        db, "telegram", "1001", full_name="First Timer", role="requester",
        tg_user_id="5001", department_id=None,
    )
    assert new_req.department_id is None

    # First choice succeeds
    updated = set_own_department(db, "telegram", "5001", env["dept"].id)
    assert updated.department_id == env["dept"].id

    # Second self-change is blocked
    with pytest.raises(ValidationError):
        set_own_department(db, "telegram", "5001", dept2.id)

    # Form payload cannot override the profile department
    created, _ = confirm_request(
        db, platform="telegram", external_user_id="5001", chat_id="5001",
        payload=_sample_payload(env, department_id=dept2.id),
        idempotency_key="k-dept-lock",
    )
    assert created.department_id == env["dept"].id
    assert created.department_name == "Buying"

    # Admin/CFO CAN still change the requester's department from the admin panel
    admin_update_user(db, "telegram", "1002", new_req.id, department_id=dept2.id)
    db.refresh(new_req)
    assert new_req.department_id == dept2.id


def test_slack_home_view_authorized_and_unauthorized(env, monkeypatch):
    from fin_requests.adapters import slack as slack_mod

    monkeypatch.setattr(slack_mod, "SessionLocal", env["Session"])
    adapter = slack_mod.SlackFinAdapter()

    ok_view = adapter._build_home_view("U01234ANNA")
    assert ok_view["type"] == "home"
    action_ids = [
        el["action_id"]
        for block in ok_view["blocks"]
        if block.get("type") == "actions"
        for el in block.get("elements", [])
    ]
    assert action_ids == ["fin_new_request", "fin_my_requests"]

    denied_view = adapter._build_home_view("UUNKNOWN999")
    assert denied_view["type"] == "home"
    assert "no_entry" in denied_view["blocks"][0]["text"]["text"]


def test_slack_open_create_modal_with_and_without_department(env, monkeypatch):
    from fin_requests.adapters import slack as slack_mod

    opened: list[dict[str, Any]] = []
    dms: list[tuple[str, str]] = []

    class FakeClient:
        def views_open(self, *, trigger_id: str, view: dict[str, Any]) -> None:
            opened.append({"trigger_id": trigger_id, "view": view})

        def conversations_open(self, *, users: list[str]) -> dict[str, Any]:
            return {"channel": {"id": f"D_{users[0]}"}}

        def chat_postMessage(self, *, channel: str, text: str, **_kwargs: Any) -> dict[str, Any]:
            dms.append((channel, text))
            return {"ts": "123.456"}

    monkeypatch.setattr(slack_mod, "SessionLocal", env["Session"])
    adapter = slack_mod.SlackFinAdapter()
    adapter._client = FakeClient()

    # Requester WITH a locked department (previously crashed with DetachedInstanceError on user.department)
    adapter._open_create_modal("U01234ANNA", "TRIG-1")
    assert len(opened) == 1
    assert opened[0]["trigger_id"] == "TRIG-1"
    view = opened[0]["view"]
    assert view["type"] == "modal"
    assert view["callback_id"] == "fin_create_modal"
    context_texts = [
        el["text"]
        for b in view["blocks"]
        if b.get("type") == "context"
        for el in b.get("elements", [])
    ]
    assert any("Buying" in t for t in context_texts)
    assert all(b.get("block_id") != "department_block" for b in view["blocks"])
    assert dms == []

    # Requester WITHOUT a department gets the department select dropdown
    admin_create_user(
        env["db"], "telegram", "1001", full_name="No Dept Slack", role="requester",
        slack_user_id="U01234NODEPT", department_id=None,
    )
    adapter._open_create_modal("U01234NODEPT", "TRIG-2")
    assert len(opened) == 2
    assert any(b.get("block_id") == "department_block" for b in opened[1]["view"]["blocks"])


def test_slack_my_requests_home_and_dm_and_post_submit_flow(env, monkeypatch):
    from fin_requests.adapters import slack as slack_mod
    from fin_requests.service import save_draft

    db = env["db"]
    monkeypatch.setattr(slack_mod, "SessionLocal", env["Session"])

    # Create 1 queued, 1 in_progress, 1 completed request for Anna (Slack)
    r_queued, _ = confirm_request(
        db, platform="slack", external_user_id="U01234ANNA", chat_id="D_ANNA",
        payload=_sample_payload(env, amount_raw="10.00"), idempotency_key="sl-q",
    )
    r_prog, _ = confirm_request(
        db, platform="slack", external_user_id="U01234ANNA", chat_id="D_ANNA",
        payload=_sample_payload(env, amount_raw="20.00"), idempotency_key="sl-p",
    )
    take_in_work(db, platform="telegram", external_user_id="3001", request_id=r_prog.id)

    r_done, _ = confirm_request(
        db, platform="slack", external_user_id="U01234ANNA", chat_id="D_ANNA",
        payload=_sample_payload(env, amount_raw="30.00"), idempotency_key="sl-d",
    )
    take_in_work(db, platform="telegram", external_user_id="3001", request_id=r_done.id)
    complete_request(
        db, platform="telegram", external_user_id="3001", request_id=r_done.id,
        payload={
            "fact_amount_raw": "30.00",
            "actual_currency_code": "USD",
            "payment_hash": "HASH-DONE-1",
            "completion_comment": "Paid",
        },
    )

    published_views: list[dict[str, Any]] = []
    sent_dms: list[dict[str, Any]] = []
    updated_dms: list[dict[str, Any]] = []

    class FakeClient:
        def conversations_open(self, *, users: list[str]) -> dict[str, Any]:
            return {"channel": {"id": f"D_{users[0]}"}}

        def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
            sent_dms.append(kwargs)
            return {"ts": f"{len(sent_dms)}.000"}

        def chat_update(self, **kwargs: Any) -> None:
            updated_dms.append(kwargs)

        def views_publish(self, *, user_id: str, view: dict[str, Any]) -> None:
            published_views.append({"user_id": user_id, "view": view})

    adapter = slack_mod.SlackFinAdapter()
    adapter._client = FakeClient()

    def _all_text(blocks: list[dict[str, Any]]) -> str:
        out: list[str] = []
        for b in blocks:
            txt = b.get("text")
            if isinstance(txt, dict) and txt.get("text"):
                out.append(txt["text"])
        return "\n".join(out)

    def _action_ids(blocks: list[dict[str, Any]]) -> list[str]:
        return [
            el["action_id"]
            for b in blocks
            if b.get("type") == "actions"
            for el in b.get("elements", [])
        ]

    # Default Home view shows active requests (queued + in_progress) and buttons, without completed
    home_default = adapter._build_home_view("U01234ANNA")
    txt_default = _all_text(home_default["blocks"])
    assert r_queued.id in txt_default
    assert r_prog.id in txt_default
    assert r_done.id not in txt_default
    assert _action_ids(home_default["blocks"]) == ["fin_new_request", "fin_my_requests"]

    # Clicking "Мои заявки" from Home updates Home view in place with active + history (no DM spam)
    adapter._send_my_requests("U01234ANNA", from_home=True)
    assert sent_dms == []
    assert len(published_views) == 1
    txt_home_hist = _all_text(published_views[0]["view"]["blocks"])
    assert r_queued.id in txt_home_hist
    assert r_prog.id in txt_home_hist
    assert r_done.id in txt_home_hist

    # Clicking "Мои заявки" from DM posts active + history AND action buttons
    adapter._send_my_requests("U01234ANNA", from_home=False)
    assert len(sent_dms) == 1
    dm_blocks = sent_dms[0]["blocks"]
    txt_dm = _all_text(dm_blocks)
    assert r_queued.id in txt_dm
    assert r_prog.id in txt_dm
    assert r_done.id in txt_dm
    assert _action_ids(dm_blocks) == ["fin_new_request", "fin_my_requests"]

    # Confirming a new request via Slack handler clears preview buttons, posts active+controls DM,
    # refreshes Home view, and enqueues sheet_sync in outbox
    class FakeApp:
        def __init__(self) -> None:
            self.actions: dict[Any, Any] = {}

        def command(self, _name: str):
            return lambda fn: fn

        def event(self, _name: str):
            return lambda fn: fn

        def view(self, _name: str):
            return lambda fn: fn

        def action(self, key: Any):
            def _dec(fn: Any):
                if isinstance(key, str):
                    self.actions[key] = fn
                return fn
            return _dec

    fake_app = FakeApp()
    adapter._register_handlers(fake_app)

    draft = save_draft(
        db, "slack", "U01234ANNA", kind="create", step="preview",
        payload=_sample_payload(env, amount_raw="45.00"), chat_id="D_U01234ANNA",
    )
    sent_dms.clear()
    updated_dms.clear()
    published_views.clear()

    acked: list[bool] = []
    fake_app.actions["fin_confirm_create"](
        lambda: acked.append(True),
        {
            "user": {"id": "U01234ANNA"},
            "channel": {"id": "D_U01234ANNA"},
            "message": {"ts": "999.111"},
        },
        {"value": str(draft.version)},
    )
    assert acked == [True]
    # Preview message updated WITH explicit blocks (old preview buttons replaced by requester edit button)
    assert len(updated_dms) == 1
    assert "blocks" in updated_dms[0]
    assert _action_ids(updated_dms[0]["blocks"]) == ["fin_edit_request"]

    # Post-submit DM includes active requests and action buttons
    assert len(sent_dms) == 1
    post_blocks = sent_dms[0]["blocks"]
    post_text = _all_text(post_blocks)
    assert r_queued.id in post_text
    assert r_prog.id in post_text
    assert r_done.id not in post_text
    assert _action_ids(post_blocks) == ["fin_new_request", "fin_my_requests"]

    # Home view refreshed automatically with the new request
    assert len(published_views) == 1
    home_after = _all_text(published_views[0]["view"]["blocks"])
    assert "45.00 USD" in home_after

    # sheet_sync job exists for the Slack-submitted request
    slack_reqs = list(db.scalars(select(FinRequest).where(FinRequest.amount_str == "45.00")))
    assert len(slack_reqs) == 1
    sync_jobs = list(
        db.scalars(
            select(FinOutbox).where(
                FinOutbox.kind == "sheet_sync",
                FinOutbox.request_id == slack_reqs[0].id,
            )
        )
    )
    assert len(sync_jobs) == 1


def test_telegram_render_worker_routing_includes_admins_and_cfo(env):
    from fin_requests.adapters.telegram import TelegramFinAdapter
    from fin_requests.service import admin_set_worker_routing, list_routable_handlers

    class FakeButton:
        def __init__(self, text: str, callback_data: str = "") -> None:
            self.text = text
            self.callback_data = callback_data

    class FakeMarkup:
        def __init__(self, row_width: int = 1) -> None:
            self.buttons: list[FakeButton] = []

        def add(self, *btns: FakeButton) -> None:
            self.buttons.extend(btns)

    class FakeTypes:
        InlineKeyboardButton = FakeButton
        InlineKeyboardMarkup = FakeMarkup

    adapter = TelegramFinAdapter()
    adapter._types = FakeTypes

    db = env["db"]
    text, kb = adapter._render_worker_routing(db)
    labels = [b.text for b in kb.buttons]
    assert any("Main Admin" in l and "Админ" in l for l in labels)
    assert any("Main CFO" in l and "CFO" in l for l in labels)
    assert any("Oleg Fin" in l and "Фин" in l for l in labels)
    assert "никто не получает" not in text

    # Turn everyone off -> shows zero-recipient warning
    for u, _ in list_routable_handlers(db):
        admin_set_worker_routing(db, "telegram", "1001", u.id, receives_requests=False)
    text_off, kb_off = adapter._render_worker_routing(db)
    assert "никто не получает" in text_off
    assert all(b.text.startswith("⬜") for b in kb_off.buttons if b.callback_data.startswith("adm:route:tog:"))


def test_slack_auto_enroll_blocks_guests_and_allows_dept_and_editable_buyer_tag(env, monkeypatch):
    from fin_requests.adapters import slack as slack_mod
    from fin_requests.config import settings as fin_settings
    from fin_requests.models import FinUser

    db = env["db"]
    monkeypatch.setattr(slack_mod, "SessionLocal", env["Session"])
    monkeypatch.setattr(fin_settings, "slack_team_id", "T_CORP")

    users_directory: dict[str, dict[str, Any]] = {
        "U01NEWEMP": {
            "ok": True,
            "user": {
                "id": "U01NEWEMP",
                "team_id": "T_CORP",
                "real_name": "Marina New",
                "profile": {"real_name": "Marina New"},
                "is_bot": False,
                "deleted": False,
                "is_restricted": False,
                "is_ultra_restricted": False,
                "is_stranger": False,
            },
        },
        "U01GUEST1": {
            "ok": True,
            "user": {"id": "U01GUEST1", "team_id": "T_CORP", "real_name": "Guest", "is_restricted": True},
        },
        "U01SINGL1": {
            "ok": True,
            "user": {"id": "U01SINGL1", "team_id": "T_CORP", "real_name": "Single", "is_ultra_restricted": True},
        },
        "U01EXTERN": {
            "ok": True,
            "user": {"id": "U01EXTERN", "team_id": "T_OTHER", "real_name": "External", "is_stranger": True},
        },
        "U01BOT001": {
            "ok": True,
            "user": {"id": "U01BOT001", "team_id": "T_CORP", "real_name": "SomeBot", "is_bot": True},
        },
        "U01DELET1": {
            "ok": True,
            "user": {"id": "U01DELET1", "team_id": "T_CORP", "real_name": "Gone", "deleted": True},
        },
    }

    opened: list[dict[str, Any]] = []
    sent_dms: list[dict[str, Any]] = []

    class FakeClient:
        def users_info(self, *, user: str) -> dict[str, Any]:
            return users_directory[user]

        def conversations_open(self, *, users: list[str]) -> dict[str, Any]:
            return {"channel": {"id": f"D_{users[0]}"}}

        def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
            sent_dms.append(kwargs)
            return {"ts": f"{len(sent_dms)}.100"}

        def views_open(self, *, trigger_id: str, view: dict[str, Any]) -> None:
            opened.append({"trigger_id": trigger_id, "view": view})

        def views_publish(self, **_kwargs: Any) -> None:
            pass

    class FakeApp:
        def __init__(self) -> None:
            self.views: dict[str, Any] = {}

        def command(self, _name: str):
            return lambda fn: fn

        def event(self, _name: str):
            return lambda fn: fn

        def action(self, _key: Any):
            return lambda fn: fn

        def view(self, key: str):
            def _dec(fn: Any):
                self.views[key] = fn
                return fn
            return _dec

    adapter = slack_mod.SlackFinAdapter()
    adapter._client = FakeClient()
    fake_app = FakeApp()
    adapter._register_handlers(fake_app)

    # _check_team fails closed on missing/mismatched team_id when FIN_SLACK_TEAM_ID is set
    assert adapter._check_team({"team_id": "T_CORP"}) is True
    assert adapter._check_team({"team_id": "T_OTHER"}) is False
    assert adapter._check_team({}) is False

    # Guests, external users, bots, and deleted accounts are rejected
    for blocked_uid in ("U01GUEST1", "U01SINGL1", "U01EXTERN", "U01BOT001", "U01DELET1"):
        v = adapter._build_home_view(blocked_uid)
        assert "no_entry" in v["blocks"][0]["text"]["text"]
        assert db.scalar(select(FinUser).where(FinUser.slack_user_id == blocked_uid)) is None

    # Regular active workspace member is auto-enrolled on first open
    home = adapter._build_home_view("U01NEWEMP")
    assert any(b.get("type") == "actions" for b in home["blocks"])
    enrolled = db.scalar(select(FinUser).where(FinUser.slack_user_id == "U01NEWEMP"))
    assert enrolled is not None
    assert enrolled.role == "requester"
    assert enrolled.full_name == "Marina New"
    assert enrolled.department_id is None
    assert enrolled.buyer_tag == ""

    # First "Новая заявка" modal has both required department dropdown and optional buyer_tag input
    adapter._open_create_modal("U01NEWEMP", "TR-1")
    blocks1 = opened[0]["view"]["blocks"]
    assert any(b.get("block_id") == "department_block" for b in blocks1)
    tag_block1 = next(b for b in blocks1 if b.get("block_id") == "buyer_tag_block")
    assert tag_block1["optional"] is True

    # Invalid submit (bad amount) must NOT lock department or save buyer_tag
    errors_seen: list[dict[str, Any]] = []
    fake_app.views["fin_create_modal"](
        lambda **kw: errors_seen.append(kw),
        {"team_id": "T_CORP", "user": {"id": "U01NEWEMP"}},
        {
            "id": "V-BAD",
            "state": {
                "values": {
                    "department_block": {"department_input": {"selected_option": {"value": str(env["dept"].id)}}},
                    "buyer_tag_block": {"buyer_tag_input": {"value": "MRN"}},
                    "category_block": {"category_input": {"selected_option": {"value": str(env["cat"].id)}}},
                    "method_block": {"method_input": {"selected_option": {"value": str(env["met_hash"].id)}}},
                    "amount_block": {"amount_input": {"value": "abc"}},
                    "currency_block": {"currency_input": {"selected_option": {"value": "USD"}}},
                    "urgency_block": {"urgency_input": {"selected_option": {"value": str(env["urg_norm"].id)}}},
                    "requisites_block": {"requisites_input": {"value": "TWallet1"}},
                    "comment_block": {"comment_input": {"value": "Test comment"}},
                }
            },
        },
    )
    assert errors_seen and errors_seen[0].get("response_action") == "errors"
    db.refresh(enrolled)
    assert enrolled.department_id is None
    assert enrolled.buyer_tag == ""

    # Valid submit locks department, saves buyer_tag, and creates the request directly
    acks: list[dict[str, Any]] = []
    fake_app.views["fin_create_modal"](
        lambda **kw: acks.append(kw),
        {"team_id": "T_CORP", "user": {"id": "U01NEWEMP"}},
        {
            "id": "V-OK-1",
            "state": {
                "values": {
                    "department_block": {"department_input": {"selected_option": {"value": str(env["dept"].id)}}},
                    "buyer_tag_block": {"buyer_tag_input": {"value": "MRN"}},
                    "category_block": {"category_input": {"selected_option": {"value": str(env["cat"].id)}}},
                    "method_block": {"method_input": {"selected_option": {"value": str(env["met_hash"].id)}}},
                    "amount_block": {"amount_input": {"value": "77.00"}},
                    "currency_block": {"currency_input": {"selected_option": {"value": "USD"}}},
                    "urgency_block": {"urgency_input": {"selected_option": {"value": str(env["urg_norm"].id)}}},
                    "requisites_block": {"requisites_input": {"value": "TWallet1"}},
                    "comment_block": {"comment_input": {"value": "First request"}},
                }
            },
        },
    )
    assert acks == [{}]
    db.refresh(enrolled)
    assert enrolled.department_id == env["dept"].id
    assert enrolled.buyer_tag == "MRN"
    req1 = db.scalar(select(FinRequest).where(FinRequest.requester_user_id == enrolled.id))
    assert req1 is not None and req1.buyer_tag == "MRN" and req1.department_name == "Buying"

    # Second modal: department is locked (no dropdown), buyer_tag is STILL editable & prefilled
    adapter._open_create_modal("U01NEWEMP", "TR-2")
    blocks2 = opened[1]["view"]["blocks"]
    assert all(b.get("block_id") != "department_block" for b in blocks2)
    tag_block2 = next(b for b in blocks2 if b.get("block_id") == "buyer_tag_block")
    assert tag_block2["element"]["initial_value"] == "MRN"

    # Updating buyer_tag on the second request updates user profile & new request only
    fake_app.views["fin_create_modal"](
        lambda **_kw: None,
        {"team_id": "T_CORP", "user": {"id": "U01NEWEMP"}},
        {
            "id": "V-OK-2",
            "state": {
                "values": {
                    "buyer_tag_block": {"buyer_tag_input": {"value": "MRN-2"}},
                    "category_block": {"category_input": {"selected_option": {"value": str(env["cat"].id)}}},
                    "method_block": {"method_input": {"selected_option": {"value": str(env["met_hash"].id)}}},
                    "amount_block": {"amount_input": {"value": "88.00"}},
                    "currency_block": {"currency_input": {"selected_option": {"value": "USD"}}},
                    "urgency_block": {"urgency_input": {"selected_option": {"value": str(env["urg_norm"].id)}}},
                    "requisites_block": {"requisites_input": {"value": "TWallet2"}},
                    "comment_block": {"comment_input": {"value": "Second request"}},
                }
            },
        },
    )
    db.refresh(enrolled)
    db.refresh(req1)
    assert enrolled.buyer_tag == "MRN-2"
    assert req1.buyer_tag == "MRN"
    req2 = db.scalar(select(FinRequest).where(FinRequest.amount_str == "88.00"))
    assert req2 is not None and req2.buyer_tag == "MRN-2"

    # Blocking the user keeps them blocked (never re-enabled by auto-enrollment)
    admin_update_user(db, "telegram", "1001", enrolled.id, is_active=False)
    blocked_home = adapter._build_home_view("U01NEWEMP")
    assert "no_entry" in blocked_home["blocks"][0]["text"]["text"]


def test_admin_delete_department_unassigns_users_and_keeps_request_snapshot(env):
    from fin_requests.models import FinDepartment, FinUser

    db = env["db"]
    extra = admin_create_department(db, "telegram", "1001", "Temp Dept")
    admin_update_user(db, "telegram", "1001", env["req_tg"].id, department_id=extra.id)
    req, _ = confirm_request(
        db, platform="telegram", external_user_id="2001", chat_id="2001",
        payload=_sample_payload(env, department_id=extra.id), idempotency_key="k-del-dept",
    )
    assert req.department_id == extra.id
    assert req.department_name == "Temp Dept"

    deleted = admin_delete_department(db, "telegram", "1002", extra.id)
    assert deleted["name"] == "Temp Dept"
    assert deleted["unassigned_users"] >= 1
    assert deleted["cleared_requests"] >= 1
    assert db.get(FinDepartment, extra.id) is None

    db.refresh(env["req_tg"])
    db.refresh(req)
    assert env["req_tg"].department_id is None
    assert req.department_id is None
    assert req.department_name == "Temp Dept"

    with pytest.raises(NotFoundError):
        admin_delete_department(db, "telegram", "1001", extra.id)
    with pytest.raises(ForbiddenError):
        admin_delete_department(db, "telegram", "2001", env["dept"].id)

    leftover = db.scalar(select(FinUser).where(FinUser.id == env["req_tg"].id))
    assert leftover is not None


def test_edit_request_rules_sheets_sync_and_notifications(env):
    from fin_requests.service import edit_request

    db = env["db"]
    cat2 = admin_create_category(db, "telegram", "1001", "Proxies")
    other_dept = admin_create_department(db, "telegram", "1001", "Other Dept")
    req, _ = confirm_request(
        db,
        platform="telegram",
        external_user_id="2001",
        chat_id="2001",
        payload=_sample_payload(env, amount_raw="100.00", requisites="OLD_WALLET_123456"),
        idempotency_key="k-edit-1",
    )
    sheet = FakeSpreadsheet()
    edited_notifs: list[tuple[str, dict[str, Any]]] = []
    refreshed: list[str] = []

    class FakeTg:
        def send_new_request_to_fin(self, _db, _req):
            pass

        def send_request_edited_to_fin(self, _db, r, payload):
            edited_notifs.append((r.id, payload))

        def refresh_request_cards(self, _db, r):
            refreshed.append(r.id)

        def notify_requester(self, _db, _r, _ev, _p):
            pass

    # Process initial creation jobs so row lands in Google Sheet first
    process_outbox_once(sheets_client=sheet, tg_adapter=FakeTg(), session_factory=env["Session"])
    assert len(sheet.sheets[ALL_REQUESTS_SHEET_NAME].rows) == 2
    assert len(sheet.sheets[STATUS_SHEET_NAMES[STATUS_QUEUED]].rows) == 2
    assert sheet.sheets[ALL_REQUESTS_SHEET_NAME].rows[1][7] == 100

    # Non-owner cannot edit
    with pytest.raises(ForbiddenError):
        edit_request(
            db,
            platform="slack",
            external_user_id="U01234ANNA",
            request_id=req.id,
            payload={"amount_raw": "200.00"},
        )

    # No-op edit does not bump version or enqueue notifications/sync
    same_req, no_changes = edit_request(
        db,
        platform="telegram",
        external_user_id="2001",
        request_id=req.id,
        payload={"amount_raw": "100.00"},
        expected_version=req.version,
    )
    assert no_changes == {}
    assert same_req.version == 1

    # Valid edit in QUEUED updates all fields EXCEPT department, even if department_id is passed
    updated, changes = edit_request(
        db,
        platform="telegram",
        external_user_id="2001",
        request_id=req.id,
        payload={
            "department_id": other_dept.id,
            "buyer_tag": "NEW_TAG",
            "category_id": cat2.id,
            "method_id": env["met_bank"].id,
            "currency_code": "BTC",
            "amount_raw": "0.00500000",
            "urgency_id": env["urg_high"].id,
            "requisites": "NEW_SECRET_WALLET_999",
            "requester_comment": "Обновлённый комментарий",
        },
        expected_version=req.version,
    )
    assert updated.version == 2
    assert updated.department_id == env["dept"].id
    assert updated.department_name == "Buying"
    assert updated.buyer_tag == "NEW_TAG"
    assert updated.category_name == "Proxies"
    assert updated.method_name == "Bank Wire"
    assert updated.requires_hash is False
    assert updated.amount_str == "0.00500000"
    assert updated.currency_code == "BTC"
    assert updated.urgency_name == "Срочная"
    assert updated.is_urgent is True
    assert updated.requisites == "NEW_SECRET_WALLET_999"
    assert updated.requester_comment == "Обновлённый комментарий"
    assert set(changes.keys()) == {
        "buyer_tag",
        "category_name",
        "method_name",
        "amount",
        "urgency_name",
        "requisites",
        "requester_comment",
    }
    # Returned changes show real values for private requester/fin messages
    assert changes["requisites"]["old"] == "OLD_WALLET_123456"
    assert changes["requisites"]["new"] == "NEW_SECRET_WALLET_999"

    # Stale expected_version is rejected
    with pytest.raises(ConflictError):
        edit_request(
            db,
            platform="telegram",
            external_user_id="2001",
            request_id=req.id,
            payload={"amount_raw": "0.00600000"},
            expected_version=1,
        )

    # Worker updates Google Sheet row IN PLACE (no duplicate row) and notifies fin workers
    process_outbox_once(sheets_client=sheet, tg_adapter=FakeTg(), session_factory=env["Session"])
    assert len(sheet.sheets[ALL_REQUESTS_SHEET_NAME].rows) == 2
    assert len(sheet.sheets[STATUS_SHEET_NAMES[STATUS_QUEUED]].rows) == 2
    row_all = sheet.sheets[ALL_REQUESTS_SHEET_NAME].rows[1]
    assert row_all[0] == req.id
    assert row_all[3] == "NEW_TAG"
    assert row_all[4] == "Buying"
    assert row_all[5] == "Proxies"
    assert row_all[6] == "Bank Wire"
    assert row_all[7] == 0.005
    assert row_all[8] == "BTC"
    assert row_all[10] == "NEW_SECRET_WALLET_999"
    assert row_all[11] == "Обновлённый комментарий"
    assert row_all[13] == "Срочная"
    assert len(edited_notifs) == 1
    assert edited_notifs[0][0] == req.id
    assert refreshed == [req.id]

    # Audit trail records edit_request with redacted requisites
    history = get_audit_history(db, req.id)
    edit_entries = [h for h in history if h.action == "edit_request"]
    assert len(edit_entries) == 1
    assert "NEW_SECRET_WALLET_999" not in str(edit_entries[0].details_json)

    # Works in POSTPONED too
    postponed = postpone_request(
        db,
        platform="telegram",
        external_user_id="3001",
        request_id=req.id,
        reason="Ждём подтверждение",
        return_date_raw=(today_local() + timedelta(days=2)).strftime("%d.%m.%Y"),
    )
    edited_post, _ = edit_request(
        db,
        platform="telegram",
        external_user_id="2001",
        request_id=postponed.id,
        payload={"requester_comment": "Уточнение по отложенной"},
    )
    assert edited_post.status == STATUS_POSTPONED
    assert edited_post.requester_comment == "Уточнение по отложенной"

    process_outbox_once(sheets_client=sheet, tg_adapter=FakeTg(), session_factory=env["Session"])
    assert len(sheet.sheets[STATUS_SHEET_NAMES[STATUS_POSTPONED]].rows) == 2
    assert sheet.sheets[STATUS_SHEET_NAMES[STATUS_POSTPONED]].rows[1][11] == "Уточнение по отложенной"

    # Cannot edit in IN_PROGRESS
    in_prog = resume_request(db, platform="telegram", external_user_id="3001", request_id=req.id)
    assert in_prog.status == STATUS_IN_PROGRESS
    with pytest.raises(ConflictError):
        edit_request(
            db,
            platform="telegram",
            external_user_id="2001",
            request_id=req.id,
            payload={"requester_comment": "Нельзя"},
        )

    # Cannot edit in COMPLETED
    complete_request(
        db,
        platform="telegram",
        external_user_id="3001",
        request_id=req.id,
        payload={
            "fact_amount_raw": "0.00500000",
            "actual_currency_code": "BTC",
            "payment_hash": "HASH-BTC-1",
            "completion_comment": "Done",
        },
    )
    with pytest.raises(ConflictError):
        edit_request(
            db,
            platform="telegram",
            external_user_id="2001",
            request_id=req.id,
            payload={"requester_comment": "Нельзя после закрытия"},
        )

    # Cannot edit in CANCELED
    req_can, _ = confirm_request(
        db,
        platform="telegram",
        external_user_id="2001",
        chat_id="2001",
        payload=_sample_payload(env),
        idempotency_key="k-edit-can",
    )
    cancel_request(db, platform="telegram", external_user_id="3001", request_id=req_can.id, reason="Дубль")
    with pytest.raises(ConflictError):
        edit_request(
            db,
            platform="telegram",
            external_user_id="2001",
            request_id=req_can.id,
            payload={"requester_comment": "Нельзя после отмены"},
        )


def test_slack_and_telegram_requester_edit_flows(env, monkeypatch):
    from fin_requests.adapters import slack as slack_mod
    from fin_requests.adapters import telegram as tg_mod

    db = env["db"]
    monkeypatch.setattr(slack_mod, "SessionLocal", env["Session"])
    cat2 = admin_create_category(db, "telegram", "1001", "Domains")

    # ---- Slack edit flow ----
    r_sl_q, _ = confirm_request(
        db,
        platform="slack",
        external_user_id="U01234ANNA",
        chat_id="D_ANNA",
        payload=_sample_payload(env, amount_raw="50.00"),
        idempotency_key="sl-edit-q",
    )
    r_sl_p, _ = confirm_request(
        db,
        platform="slack",
        external_user_id="U01234ANNA",
        chat_id="D_ANNA",
        payload=_sample_payload(env, amount_raw="60.00"),
        idempotency_key="sl-edit-p",
    )
    take_in_work(db, platform="telegram", external_user_id="3001", request_id=r_sl_p.id)
    r_sl_post, _ = confirm_request(
        db,
        platform="slack",
        external_user_id="U01234ANNA",
        chat_id="D_ANNA",
        payload=_sample_payload(env, amount_raw="70.00"),
        idempotency_key="sl-edit-post",
    )
    postpone_request(
        db,
        platform="telegram",
        external_user_id="3001",
        request_id=r_sl_post.id,
        reason="Later",
        return_date_raw=(today_local() + timedelta(days=1)).strftime("%d.%m.%Y"),
    )

    opened_views: list[dict[str, Any]] = []
    sent_dms: list[dict[str, Any]] = []
    updated_dms: list[dict[str, Any]] = []
    published_views: list[dict[str, Any]] = []

    class FakeSlackClient:
        def conversations_open(self, *, users):
            return {"channel": {"id": f"D_{users[0]}"}}

        def chat_postMessage(self, **kwargs):
            sent_dms.append(kwargs)
            return {"ts": f"{len(sent_dms)}.000"}

        def chat_update(self, **kwargs):
            updated_dms.append(kwargs)

        def views_open(self, **kwargs):
            opened_views.append(kwargs)

        def views_publish(self, **kwargs):
            published_views.append(kwargs)

    class FakeApp:
        def __init__(self):
            self.actions: dict[str, Any] = {}
            self.views: dict[str, Any] = {}

        def command(self, _name):
            return lambda fn: fn

        def event(self, _name):
            return lambda fn: fn

        def view(self, name):
            def _dec(fn):
                self.views[name] = fn
                return fn
            return _dec

        def action(self, key):
            def _dec(fn):
                if isinstance(key, str):
                    self.actions[key] = fn
                return fn
            return _dec

    slack_adapter = slack_mod.SlackFinAdapter()
    slack_adapter._client = FakeSlackClient()
    app = FakeApp()
    slack_adapter._register_handlers(app)

    # Home view shows Edit accessory ONLY on QUEUED & POSTPONED, not IN_PROGRESS
    home = slack_adapter._build_home_view("U01234ANNA")
    edit_vals = [
        b["accessory"]["value"].split(":")[0]
        for b in home["blocks"]
        if b.get("accessory", {}).get("action_id") == "fin_edit_request"
    ]
    assert set(edit_vals) == {r_sl_q.id, r_sl_post.id}
    assert r_sl_p.id not in edit_vals

    # Clicking edit on IN_PROGRESS sends warning DM and opens no modal
    app.actions["fin_edit_request"](
        lambda: None,
        {"user": {"id": "U01234ANNA"}, "trigger_id": "T1"},
        {"value": f"{r_sl_p.id}:{r_sl_p.version}"},
    )
    assert opened_views == []
    assert any("нельзя редактировать" in dm["text"] for dm in sent_dms)

    # Clicking edit on QUEUED opens prefilled modal without department select
    app.actions["fin_edit_request"](
        lambda: None,
        {"user": {"id": "U01234ANNA"}, "trigger_id": "T2"},
        {"value": f"{r_sl_q.id}:{r_sl_q.version}"},
    )
    assert len(opened_views) == 1
    modal_view = opened_views[0]["view"]
    assert modal_view["callback_id"] == "fin_edit_modal"
    assert modal_view["private_metadata"] == f"{r_sl_q.id}:{r_sl_q.version}"
    assert not any(b.get("block_id") == "department_block" for b in modal_view["blocks"])

    # Submitting edit modal updates the request without mutating user.buyer_tag
    acks: list[dict[str, Any]] = []
    app.views["fin_edit_modal"](
        lambda **kw: acks.append(kw),
        {"user": {"id": "U01234ANNA"}},
        {
            "private_metadata": modal_view["private_metadata"],
            "state": {
                "values": {
                    "buyer_tag_block": {"buyer_tag_input": {"value": "REQ_ONLY_TAG"}},
                    "category_block": {"category_input": {"selected_option": {"value": str(cat2.id)}}},
                    "method_block": {"method_input": {"selected_option": {"value": str(env["met_hash"].id)}}},
                    "amount_block": {"amount_input": {"value": "99.50"}},
                    "currency_block": {"currency_input": {"selected_option": {"value": "USD"}}},
                    "urgency_block": {"urgency_input": {"selected_option": {"value": str(env["urg_high"].id)}}},
                    "requisites_block": {"requisites_input": {"value": "TNewWallet"}},
                    "comment_block": {"comment_input": {"value": "Edited via Slack"}},
                }
            },
        },
    )
    assert acks == [{}]
    db.refresh(r_sl_q)
    db.refresh(env["req_sl"])
    assert r_sl_q.amount_str == "99.50"
    assert r_sl_q.category_name == "Domains"
    assert r_sl_q.buyer_tag == "REQ_ONLY_TAG"
    assert r_sl_q.requester_comment == "Edited via Slack"
    assert env["req_sl"].buyer_tag == "ANN"  # profile default untouched
    assert any("`TAbc123Wallet` → `TNewWallet`" in dm["text"] and "REDACTED" not in dm["text"] for dm in sent_dms)

    # ---- Telegram edit flow ----
    r_tg, _ = confirm_request(
        db,
        platform="telegram",
        external_user_id="2001",
        chat_id="2001",
        payload=_sample_payload(env, amount_raw="12.00"),
        idempotency_key="tg-edit-1",
    )
    tg_adapter = tg_mod.TelegramFinAdapter()

    class FakeTypes:
        class InlineKeyboardMarkup:
            def __init__(self, row_width=1):
                self.buttons = []

            def add(self, *btns):
                self.buttons.extend(btns)

            def row(self, *btns):
                self.buttons.extend(btns)

        class InlineKeyboardButton:
            def __init__(self, text, callback_data=""):
                self.text = text
                self.callback_data = callback_data

    tg_adapter._types = FakeTypes
    tg_sent: list[tuple[str, str, Any]] = []
    tg_adapter._safe_send = lambda chat_id, text, reply_markup=None: tg_sent.append((str(chat_id), text, reply_markup))

    assert tg_adapter._requester_card_markup(r_tg) is not None
    assert tg_adapter._requester_card_markup(r_sl_post) is not None
    assert tg_adapter._requester_card_markup(r_sl_p) is None

    # Open edit menu, change amount & comment, save
    tg_adapter._handle_callback(db, None, "2001", "2001", 10, f"req:edit:{r_tg.id}:{r_tg.version}")
    from fin_requests.service import get_draft

    draft = get_draft(db, "telegram", "2001")
    assert draft is not None and draft.kind == "edit"
    tg_adapter._handle_callback(db, None, "2001", "2001", 11, "ed:f:amount")
    draft = get_draft(db, "telegram", "2001")
    tg_adapter._handle_draft_text(db, "2001", "2001", env["req_tg"], draft, "25.75")
    draft = get_draft(db, "telegram", "2001")
    tg_adapter._handle_callback(db, None, "2001", "2001", 12, "ed:f:requester_comment")
    draft = get_draft(db, "telegram", "2001")
    tg_adapter._handle_draft_text(db, "2001", "2001", env["req_tg"], draft, "Edited in TG")
    draft = get_draft(db, "telegram", "2001")
    tg_adapter._main_menu_markup = lambda _u: None
    tg_adapter._handle_callback(db, None, "2001", "2001", 13, f"ed:save:{draft.version}")

    db.refresh(r_tg)
    assert r_tg.amount_str == "25.75"
    assert r_tg.requester_comment == "Edited in TG"
    assert get_draft(db, "telegram", "2001") is None

    # Notification helper sends full edit diff (including requisites) to fin handlers with Open button
    tg_sent.clear()
    tg_adapter.send_request_edited_to_fin(
        db,
        r_tg,
        {
            "editor_name": "Ivan Buyer",
            "changes": {
                "amount": {"old": "12.00 USD", "new": "25.75 USD"},
                "requisites": {"old": "OLD_ADDR", "new": "NEW_ADDR_12345"},
            },
        },
    )
    assert len(tg_sent) >= 1
    assert all("25.75 USD" in msg for _, msg, _ in tg_sent)
    assert all("<code>OLD_ADDR</code> → <code>NEW_ADDR_12345</code>" in msg for _, msg, _ in tg_sent)
    assert all("REDACTED" not in msg for _, msg, _ in tg_sent)
    assert all(kb.buttons[0].callback_data == f"fc:{r_tg.id}" for _, _, kb in tg_sent)


def test_notification_wording_and_slack_dm_link(env, monkeypatch):
    from fin_requests import config as cfg_mod
    from fin_requests.adapters import slack as slack_mod
    from fin_requests.adapters import telegram as tg_mod
    from fin_requests.formatters import format_request_card_tg, slack_dm_url

    db = env["db"]
    monkeypatch.setattr(cfg_mod.settings, "slack_team_id", "T01234TEAM")

    r_sl, _ = confirm_request(
        db,
        platform="slack",
        external_user_id="U01234ANNA",
        chat_id="D_ANNA",
        payload=_sample_payload(env, amount_raw="15.00"),
        idempotency_key="sl-link-1",
    )
    r_tg, _ = confirm_request(
        db,
        platform="telegram",
        external_user_id="2001",
        chat_id="2001",
        payload=_sample_payload(env, amount_raw="16.00"),
        idempotency_key="tg-link-1",
    )

    # Slack DM link is HTTPS app_redirect targeting the requester's user ID + team ID
    assert slack_dm_url(r_sl) == "https://slack.com/app_redirect?channel=U01234ANNA&team=T01234TEAM"
    assert slack_dm_url(r_tg) is None

    fin_card_sl = format_request_card_tg(r_sl, for_fin=True)
    assert "Ссылка на Slack DM" in fin_card_sl
    assert "https://slack.com/app_redirect?channel=U01234ANNA&amp;team=T01234TEAM" in fin_card_sl
    assert "Ссылка на Slack DM" not in format_request_card_tg(r_sl, for_fin=False)
    assert "Ссылка на Slack DM" not in format_request_card_tg(r_tg, for_fin=True)

    # TG status wording
    tg_adapter = tg_mod.TelegramFinAdapter()
    tg_msgs: list[str] = []
    tg_adapter._safe_send = lambda _cid, text, reply_markup=None: tg_msgs.append(text)
    tg_adapter.notify_requester(db, r_tg, "status", {"status": STATUS_IN_PROGRESS, "assignee_name": "Oleg Fin"})
    assert f"Вашу заявку {r_tg.id} взяли в работу" in tg_msgs[-1]
    tg_adapter.notify_requester(db, r_tg, "status", {"status": STATUS_POSTPONED, "reason": "Ждём"})
    assert f"Вашу заявку {r_tg.id} отложили" in tg_msgs[-1]
    tg_adapter.notify_requester(db, r_tg, "status", {"status": STATUS_QUEUED, "reason": "Возврат"})
    assert f"Вашу заявку {r_tg.id} вернули в очередь" in tg_msgs[-1]

    # Slack status wording
    slack_adapter = slack_mod.SlackFinAdapter()
    sl_msgs: list[str] = []

    class FakeClient:
        def conversations_open(self, *, users):
            return {"channel": {"id": "D_ANNA"}}

        def chat_postMessage(self, **kwargs):
            sl_msgs.append(kwargs["text"])
            return {"ts": "1.0"}

        def views_publish(self, **_kwargs):
            pass

    slack_adapter._client = FakeClient()
    slack_adapter.notify_requester(db, r_sl, "status", {"status": STATUS_IN_PROGRESS, "assignee_name": "Oleg Fin"})
    assert f"Вашу заявку {r_sl.id} взяли в работу" in sl_msgs[-1]
    slack_adapter.notify_requester(db, r_sl, "status", {"status": STATUS_POSTPONED, "reason": "Ждём"})
    assert f"Вашу заявку {r_sl.id} отложили" in sl_msgs[-1]
    slack_adapter.notify_requester(db, r_sl, "status", {"status": STATUS_QUEUED, "reason": "Возврат"})
    assert f"Вашу заявку {r_sl.id} вернули в очередь" in sl_msgs[-1]

    # Fin edit notification for Slack-sourced request also includes the Slack DM link
    class FakeTypes:
        class InlineKeyboardMarkup:
            def __init__(self, row_width=1):
                self.buttons = []

            def add(self, *btns):
                self.buttons.extend(btns)

        class InlineKeyboardButton:
            def __init__(self, text, callback_data=""):
                self.text = text
                self.callback_data = callback_data

    tg_adapter._types = FakeTypes
    tg_msgs.clear()
    tg_adapter.send_request_edited_to_fin(db, r_sl, {"editor_name": "Anna Slack", "changes": {}})
    assert any("Ссылка на Slack DM" in m and "channel=U01234ANNA" in m for m in tg_msgs)












