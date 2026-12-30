"""Tests for farm account ledger backfill, bootstrap migration, and NocoDB REST v2 sync."""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.bootstrap import bootstrap
from app.config import settings
from app.db import Base
from app.models import FarmAdAccount, FarmRequest, FarmSocialAccount
from app.services import farm_accounts as fa
from app.services import nocodb_sync as ns


@pytest.fixture()
def ledger_db(monkeypatch):
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    maker = sessionmaker(bind=eng)
    db = maker()
    monkeypatch.setattr(settings, "NOCODB_BASE_URL", "https://app.nocodb.com")
    monkeypatch.setattr(settings, "NOCODB_TABLE_ID", "mmzzyjtcr57w56k")
    monkeypatch.setattr(settings, "NOCODB_API_TOKEN", "")
    monkeypatch.setattr(settings, "NOCODB_PUSH_ENABLED", False)
    monkeypatch.setattr(settings, "NOCODB_AUTH_SCHEME", "xc-token")
    monkeypatch.setattr(settings, "NOCODB_FIELD_MAP_JSON", "")
    yield db
    db.close()
    eng.dispose()


def test_nocodb_disabled_is_safe_noop(ledger_db):
    assert ns.enabled() is False
    assert ns.push_enabled() is False
    assert ns.push_pending_accounts(ledger_db) == {"synced": 0, "failed": 0}
    assert ns.pull_spend_and_status(ledger_db) == {"scanned": 0, "updated": 0, "unmatched": 0}


def test_nocodb_push_create_failure_retry_and_patch(ledger_db, monkeypatch):
    monkeypatch.setattr(settings, "NOCODB_API_TOKEN", "test-tok")
    monkeypatch.setattr(settings, "NOCODB_PUSH_ENABLED", True)

    acct = FarmAdAccount(
        account_id="ACC-1",
        request_id=42,
        social_name="King A",
        bm_id="BM-1",
        requester_tg_id="10",
        requester_name="Buyer",
        requester_tag="alpha",
        operator_tg_id="888",
        operator_name="Саша",
        status="active",
        nocodb_sync_status="pending",
        issued_at=1700000000.0,
        updated_at=1700000000.0,
    )
    ledger_db.add(acct)
    ledger_db.commit()

    seen: list[tuple[str, str, dict | None]] = []

    def handler_fail(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), None))
        assert request.headers.get("xc-token") == "test-tok"
        return httpx.Response(500, json={"error": "boom"})

    with httpx.Client(transport=httpx.MockTransport(handler_fail)) as client:
        assert ns.push_account(ledger_db, acct, client=client) is False
    assert acct.nocodb_sync_status == "failed"
    assert acct.nocodb_sync_error

    def handler_ok(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"list": []})
        if request.method == "POST":
            import json
            body = json.loads(request.content.decode("utf-8"))
            seen.append((request.method, str(request.url), body))
            assert body["Номер кабинета"] == "ACC-1"
            assert body["Кинг"] == "King A"
            assert body["БМ"] == "BM-1"
            assert body["Имя баера"] == "alpha"
            assert body["Статус готовности"] == "У баера"
            return httpx.Response(200, json={"Id": 99})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler_ok)) as client:
        assert ns.push_account(ledger_db, acct, client=client) is True
    assert acct.nocodb_sync_status == "synced"
    assert acct.nocodb_record_id == "99"
    assert acct.nocodb_sync_error == ""

    # Second push uses PATCH with Id=99
    patch_seen = {"ok": False}

    def handler_patch(request: httpx.Request) -> httpx.Response:
        import json
        assert request.method == "PATCH"
        body = json.loads(request.content.decode("utf-8"))
        assert body["Id"] == 99
        patch_seen["ok"] = True
        return httpx.Response(200, json={"Id": 99})

    with httpx.Client(transport=httpx.MockTransport(handler_patch)) as client:
        assert ns.push_account(ledger_db, acct, client=client) is True
    assert patch_seen["ok"] is True


def test_nocodb_pull_spend_and_status_paginated(ledger_db, monkeypatch):
    monkeypatch.setattr(settings, "NOCODB_API_TOKEN", "test-tok")
    a1 = FarmAdAccount(
        account_id="1001", requester_tg_id="1", requester_tag="t1",
        status="active", nocodb_sync_status="pending", issued_at=100.0, updated_at=100.0,
    )
    a2 = FarmAdAccount(
        account_id="1002", requester_tg_id="1", requester_tag="t1",
        status="active", nocodb_sync_status="synced", issued_at=100.0, updated_at=100.0,
    )
    ledger_db.add_all([a1, a2])
    ledger_db.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", "0"))
        if offset == 0:
            return httpx.Response(200, json={
                "list": [
                    {
                        "Id": 1,
                        "Номер кабинета": "1001",
                        "Статус готовности": "В бане",
                        "Спенд баер": "1 250,50",
                        "Спенд фарм": 300,
                        "Кинг": "King Sync",
                        "БМ": "BM-SYNC",
                    },
                ],
                "pageInfo": {"isLastPage": False},
            })
        return httpx.Response(200, json={
            "list": [
                {
                    "Id": 2,
                    "Номер кабинета": "1002",
                    "Статус готовности": "У баера",
                    "Спенд баер": 40.25,
                    "Спенд фарм": None,
                },
                {
                    "Id": 3,
                    "Номер кабинета": "UNKNOWN-999",
                    "Статус готовности": "В работе",
                },
            ],
            "pageInfo": {"isLastPage": True},
        })

    real_client = httpx.Client

    def mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", mock_client)
    stats = ns.pull_spend_and_status(ledger_db, page_size=1)
    assert stats == {"scanned": 3, "updated": 2, "unmatched": 1}

    ledger_db.refresh(a1)
    ledger_db.refresh(a2)
    assert a1.status == "banned"
    assert a1.nocodb_raw_status == "В бане"
    assert a1.spend == pytest.approx(1250.5)
    assert a1.farm_spend == pytest.approx(300.0)
    assert a1.social_name == "King Sync"
    assert a1.bm_id == "BM-SYNC"
    assert a1.nocodb_sync_status == "synced"
    assert a1.spend_synced_at is not None

    assert a2.status == "active"
    assert a2.spend == pytest.approx(40.25)


def test_backfill_idempotent_and_bootstrap_migration():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with eng.connect() as conn:
        # Simulate legacy farm_egor_requests table without request_kind column
        conn.execute(text("""
            CREATE TABLE farm_egor_requests (
                id INTEGER PRIMARY KEY,
                queue_key VARCHAR(40) NOT NULL DEFAULT 'farm_egor',
                department_id INTEGER,
                status VARCHAR(20) NOT NULL DEFAULT 'done',
                requester_tg_id VARCHAR(32) NOT NULL,
                requester_tg_chat_id VARCHAR(32) NOT NULL,
                requester_name VARCHAR(200) NOT NULL DEFAULT '',
                operator_tg_id VARCHAR(32),
                operator_name VARCHAR(200) NOT NULL DEFAULT '',
                tag VARCHAR(120) NOT NULL DEFAULT '',
                consumable_type VARCHAR(20) NOT NULL DEFAULT '',
                priority VARCHAR(20) NOT NULL DEFAULT 'normal',
                needs_new_soc BOOLEAN NOT NULL DEFAULT 0,
                ad_accounts_count INTEGER NOT NULL DEFAULT 0,
                cost FLOAT,
                creation_data_json JSON NOT NULL DEFAULT '{}',
                completion_data_json JSON NOT NULL DEFAULT '{}',
                cancel_reason TEXT NOT NULL DEFAULT '',
                requester_tg_message_id INTEGER,
                operator_tg_chat_id VARCHAR(32),
                operator_tg_message_id INTEGER,
                created_at FLOAT NOT NULL,
                taken_at FLOAT,
                resolved_at FLOAT,
                updated_at FLOAT
            )
        """))
        conn.commit()
    Base.metadata.create_all(eng)
    maker = sessionmaker(bind=eng)
    db = maker()

    bootstrap(db)
    cols = {row[1] for row in db.execute(text("PRAGMA table_info(farm_requests)"))}
    assert "request_kind" in cols

    db.add(FarmRequest(
        queue_key="farm_requests", status="done", request_kind="standard",
        requester_tg_id="10", requester_tg_chat_id="10", requester_name="Buyer",
        operator_tg_id="99", operator_name="Егор", tag="alpha",
        consumable_type="avtik", priority="normal", ad_accounts_count=2, cost=50.0,
        creation_data_json={"tag": "alpha", "target_soc": "Hist Soc"},
        completion_data_json={"soc_name": "Hist Soc", "ad_account_ids": "9001, 9002", "cost": 50.0},
        created_at=100.0, taken_at=120.0, resolved_at=200.0, updated_at=200.0,
    ))
    db.commit()

    first = fa.backfill_accounts_from_requests(db)
    assert first["requests_processed"] == 1
    assert db.query(FarmAdAccount).count() == 2
    assert db.query(FarmSocialAccount).count() == 1

    second = fa.backfill_accounts_from_requests(db)
    assert second["requests_processed"] == 0
    assert db.query(FarmAdAccount).count() == 2
    db.close()
    eng.dispose()


def test_bootstrap_adds_card_number_to_legacy_farm_ad_accounts():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with eng.connect() as conn:
        conn.execute(text("""
            CREATE TABLE farm_ad_accounts (
                id INTEGER PRIMARY KEY,
                account_id VARCHAR(120) NOT NULL UNIQUE,
                request_id INTEGER,
                social_account_id INTEGER,
                social_name VARCHAR(300) NOT NULL DEFAULT '',
                bm_id VARCHAR(120) NOT NULL DEFAULT '',
                requester_tg_id VARCHAR(32) NOT NULL DEFAULT '',
                requester_name VARCHAR(200) NOT NULL DEFAULT '',
                requester_tag VARCHAR(120) NOT NULL DEFAULT '',
                operator_tg_id VARCHAR(32),
                operator_name VARCHAR(200) NOT NULL DEFAULT '',
                status VARCHAR(30) NOT NULL DEFAULT 'active',
                nocodb_raw_status VARCHAR(80) NOT NULL DEFAULT '',
                spend FLOAT,
                farm_spend FLOAT,
                spend_currency VARCHAR(16) NOT NULL DEFAULT '$',
                spend_synced_at FLOAT,
                nocodb_record_id VARCHAR(64),
                nocodb_sync_status VARCHAR(20) NOT NULL DEFAULT 'skipped',
                nocodb_sync_error TEXT NOT NULL DEFAULT '',
                issued_at FLOAT NOT NULL DEFAULT 0,
                updated_at FLOAT NOT NULL DEFAULT 0
            )
        """))
        conn.execute(text("INSERT INTO farm_ad_accounts (account_id) VALUES ('OLD-1')"))
        conn.commit()
    Base.metadata.create_all(eng)
    maker = sessionmaker(bind=eng)
    db = maker()

    bootstrap(db)
    cols = {row[1] for row in db.execute(text("PRAGMA table_info(farm_ad_accounts)"))}
    assert {
        "card_number",
        "card_spend",
        "card_spend_currency",
        "card_spend_synced_at",
        "ecards_card_id",
    }.issubset(cols)
    indexes = {row[1] for row in db.execute(text("PRAGMA index_list(farm_ad_accounts)"))}
    assert "ix_farm_ad_accounts_card_number" in indexes
    row = db.execute(
        text("SELECT account_id, card_number, card_spend, card_spend_currency, card_spend_synced_at, ecards_card_id FROM farm_ad_accounts")
    ).one()
    assert tuple(row) == ("OLD-1", "", None, "$", None, None)

    # Re-running bootstrap is idempotent.
    bootstrap(db)
    row2 = db.execute(text("SELECT account_id, card_number, card_spend_currency FROM farm_ad_accounts")).one()
    assert tuple(row2) == ("OLD-1", "", "$")
    db.close()
    eng.dispose()
