"""Tests for eCards API card lookup, paginated transaction spend summing, and DB sync."""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base
from app.models import FarmAdAccount
from app.services import ecards_sync as es


@pytest.fixture()
def ecards_db(monkeypatch):
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    maker = sessionmaker(bind=eng)
    db = maker()
    monkeypatch.setattr(settings, "ECARDS_API_KEY", "test-key")
    monkeypatch.setattr(settings, "ECARDS_BASE_URL", "https://ecards.example.com/api/modern/api-external/v1")
    monkeypatch.setattr(settings, "FARM_REQUESTS_COST_CURRENCY", "$")
    yield db
    db.close()
    eng.dispose()


def test_ecards_disabled_is_safe_noop(ecards_db, monkeypatch):
    monkeypatch.setattr(settings, "ECARDS_API_KEY", "")
    assert es.enabled() is False
    assert es.pull_card_spend(ecards_db) == {
        "cards_checked": 0,
        "cards_updated": 0,
        "cards_missing": 0,
        "cards_failed": 0,
        "accounts_updated": 0,
    }


def test_fetch_card_total_spend_paginated_sub_add_and_filter(ecards_db):
    seen_offsets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer test-key"
        assert request.url.path.endswith("/transaction")
        assert request.url.params.get_list("filterCardId[]") == ["1502166"]
        assert request.url.params.get_list("filterTransactionType[]") == ["card_operation"]
        offset = request.url.params.get("offset", "0")
        seen_offsets.append(offset)
        if offset == "0":
            return httpx.Response(200, json={
                "meta": {},
                "data": {
                    "content": [
                        {"id": 1, "type": "card_operation", "method": "sub", "value": "7"},
                        {"id": 2, "type": "card_operation", "method": "sub", "value": "3.08"},
                        {"id": 3, "type": "card_close", "method": "sub", "value": "999"},
                    ],
                    "last": False,
                },
            })
        return httpx.Response(200, json={
            "meta": {},
            "data": {
                "content": [
                    {"id": 4, "type": "card_operation", "method": "sub", "value": "2"},
                    {"id": 5, "type": "card_operation", "method": "add", "value": "1.08"},
                ],
                "last": True,
            },
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        total = es.fetch_card_total_spend(client, 1502166, page_size=3)

    assert seen_offsets == ["0", "3"]
    assert total == pytest.approx(11.0)


def test_pull_card_spend_deduplicates_shared_card_caches_id_and_handles_errors(ecards_db):
    a1 = FarmAdAccount(account_id="ACT-1", card_number="5177467468580904", issued_at=1.0, updated_at=1.0)
    a2 = FarmAdAccount(account_id="ACT-2", card_number="5177467468580904", issued_at=1.0, updated_at=1.0)
    a_miss = FarmAdAccount(account_id="ACT-MISS", card_number="4000000000000001", issued_at=1.0, updated_at=1.0)
    a_err = FarmAdAccount(account_id="ACT-ERR", card_number="4000000000000002", issued_at=1.0, updated_at=1.0)
    a_no_card = FarmAdAccount(account_id="ACT-NOCARD", card_number="", issued_at=1.0, updated_at=1.0)
    ecards_db.add_all([a1, a2, a_miss, a_err, a_no_card])
    ecards_db.commit()

    hits: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        hits[path] = hits.get(path, 0) + 1
        if path.endswith("/card"):
            search = request.url.params.get("search")
            if search == "5177467468580904":
                return httpx.Response(200, json={
                    "meta": {},
                    "data": {
                        "content": [
                            {"id": 999999, "cardNumber": "5177467468580999", "currency": "eur"},
                            {"id": 1502166, "cardNumber": "5177467468580904", "currency": "usd"},
                        ],
                        "last": True,
                    },
                })
            if search == "4000000000000001":
                return httpx.Response(200, json={"meta": {}, "data": {"content": [], "last": True}})
            if search == "4000000000000002":
                return httpx.Response(500, json={"error": "boom"})
        if path.endswith("/transaction"):
            assert request.url.params.get_list("filterCardId[]") == ["1502166"]
            return httpx.Response(200, json={
                "meta": {},
                "data": {
                    "content": [
                        {"id": 10, "type": "card_operation", "method": "sub", "value": "26.24"},
                    ],
                    "last": True,
                },
            })
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res1 = es.pull_card_spend(ecards_db, client=client)

    assert res1 == {
        "cards_checked": 3,
        "cards_updated": 1,
        "cards_missing": 1,
        "cards_failed": 1,
        "accounts_updated": 2,
    }
    ecards_db.refresh(a1)
    ecards_db.refresh(a2)
    ecards_db.refresh(a_miss)
    ecards_db.refresh(a_err)
    assert a1.ecards_card_id == 1502166
    assert a1.card_spend == pytest.approx(26.24)
    assert a1.card_spend_currency == "$"
    assert a1.card_spend_synced_at is not None
    assert a2.card_spend == pytest.approx(26.24)
    assert a2.ecards_card_id == 1502166
    assert a_miss.card_spend is None
    assert a_err.card_spend is None

    # Second run with only the cached card skips GET /card completely.
    hits.clear()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res2 = es.pull_card_spend(ecards_db, card_numbers={"5177467468580904"}, client=client)
    assert res2["cards_updated"] == 1
    assert not any(p.endswith("/card") for p in hits)
    assert sum(v for p, v in hits.items() if p.endswith("/transaction")) == 1
