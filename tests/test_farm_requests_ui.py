"""Tests for department request stats, unified /requests tabs, dept pages, and magic links."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base, get_db
from app.main import app
from app.models import AccountRequest, Department, FarmRequest, RequestShareLink, User
from app.rules import load_template
from app.security import hash_password
from app.services import farm_requests_stats as drs
from app.services import slack_requests as sr


@pytest.fixture()
def dept_ui_env(monkeypatch):
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    maker = sessionmaker(bind=eng)
    s = maker()

    ops_dept = Department(
        slug="ops",
        name="Операционный отдел",
        kpi_holder="Оператор",
        rules_json=load_template("fixed_salary").model_dump(mode="json"),
        request_queue_key="farm_requests",
    )
    s.add(ops_dept)
    s.flush()

    s.add_all([
        User(email="admin@x.io", password_hash=hash_password("pass-word-1"), role="admin", status="active",
             full_name="Админ"),
        User(email="emp@x.io", password_hash=hash_password("pass-word-1"), role="employee", status="active",
             department_id=ops_dept.id, full_name="Оператор"),
    ])

    t1 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc).timestamp()
    t2 = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc).timestamp()
    t3 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc).timestamp()

    s.add_all([
        AccountRequest(channel_id="C1", ts="1", requester_id="UB1", handler_id="UW1",
                       text="Замените прокси", created_at=t1, first_response_at=t1 + 60,
                       resolved_at=t1 + 600, resolved_by="phrase"),
        FarmRequest(
            queue_key="farm_requests", department_id=ops_dept.id, status="done",
            requester_tg_id="10", requester_tg_chat_id="10", requester_name="Баер А",
            operator_tg_id="99", operator_name="Оператор",
            tag="alpha", consumable_type="logs", priority="urgent",
            needs_new_soc=True, ad_accounts_count=4, cost=200.0,
            creation_data_json={
                "tag": "alpha", "target_soc": "", "needs_new_soc": True,
                "consumable_type": "logs", "ad_accounts_count": 4,
                "tz_currency": "UTC+3 USD", "priority": "urgent",
            },
            completion_data_json={
                "soc_name": "Soc Alpha", "ad_account_ids": "1, 2, 3, 4", "cost": 200.0,
                "result": "Выданы кабинеты 1-4",
            },
            created_at=t1, taken_at=t1 + 300, resolved_at=t1 + 1800, updated_at=t1 + 1800,
        ),
        FarmRequest(
            queue_key="farm_requests", department_id=ops_dept.id, status="done",
            requester_tg_id="11", requester_tg_chat_id="11", requester_name="Баер Б",
            operator_tg_id="99", operator_name="Оператор",
            tag="beta", consumable_type="autoregs", priority="normal",
            needs_new_soc=False, ad_accounts_count=2, cost=50.0,
            creation_data_json={
                "tag": "beta", "target_soc": "Existing Soc", "needs_new_soc": False,
                "consumable_type": "autoregs", "ad_accounts_count": 2,
                "tz_currency": "", "priority": "normal",
            },
            completion_data_json={
                "soc_name": "Existing Soc", "ad_account_ids": "5, 6", "cost": 50.0,
            },
            created_at=t2, taken_at=t2 + 120, resolved_at=t2 + 900, updated_at=t2 + 900,
        ),
        FarmRequest(
            queue_key="farm_requests", department_id=ops_dept.id, status="new",
            requester_tg_id="12", requester_tg_chat_id="12", requester_name="Баер В",
            tag="alpha", consumable_type="logs", priority="urgent",
            needs_new_soc=False, ad_accounts_count=1,
            creation_data_json={
                "tag": "alpha", "target_soc": "Soc C", "needs_new_soc": False,
                "consumable_type": "logs", "ad_accounts_count": 1,
                "tz_currency": "", "priority": "urgent",
            },
            completion_data_json={},
            created_at=t3, updated_at=t3,
        ),
    ])
    s.commit()

    monkeypatch.setattr(settings, "SLACK_BOT_TOKEN", "")
    monkeypatch.setattr(settings, "FARM_REQUESTS_QUEUE_KEY", "farm_requests")
    monkeypatch.setattr(settings, "FARM_REQUESTS_COST_CURRENCY", "$")
    monkeypatch.setattr(sr, "_channel_names_cache", {"C1": "#buying"})
    monkeypatch.setattr(sr, "_channel_names_expires", 9e12)
    monkeypatch.setattr(sr, "_user_names_cache", {"UW1": "Олеся", "UB1": "Баер"})
    monkeypatch.setattr(sr, "_user_names_expires", {"UW1": 9e12, "UB1": 9e12})

    def override():
        ss = maker()
        try:
            yield ss
        finally:
            ss.close()

    app.dependency_overrides[get_db] = override
    with TestClient(app) as client:
        yield client, s, ops_dept

    app.dependency_overrides.clear()
    s.close()
    eng.dispose()


def _login(client: TestClient, email: str = "admin@x.io"):
    r = client.post("/login", data={"email": email, "password": "pass-word-1"}, follow_redirects=False)
    assert r.status_code == 303


def test_stats_view_calculations(dept_ui_env):
    _client, s, _dept = dept_ui_env
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    view = drs.build_farm_requests_view(s, queue_key="farm_requests", period="month", ref_date="2026-12", now=now)
    st = view["stats"]
    assert st["created_count"] == 3
    assert st["done_count"] == 2
    assert st["open_count"] == 1
    assert st["urgent_open_count"] == 1
    assert st["total_accounts"] == 6
    assert st["total_cost"] == pytest.approx(250.0)
    assert st["avg_cost_per_account"] == pytest.approx(41.67)
    assert st["median_resolution_seconds"] == pytest.approx(1350.0)
    assert {x["key"] for x in view["by_consumable"]} == {"logs", "autoregs"}
    assert view["by_tag"][0]["name"] == "alpha"

    filtered = drs.build_farm_requests_view(
        s, queue_key="farm_requests", period="month", ref_date="2026-12",
        consumable_type="autoregs", now=now,
    )
    assert filtered["stats"]["created_count"] == 1
    assert filtered["stats"]["total_cost"] == pytest.approx(50.0)


def test_unified_requests_tabs_and_dept_pages(dept_ui_env):
    client, _s, _dept = dept_ui_env
    _login(client)

    r_buy = client.get("/requests")
    assert r_buy.status_code == 200
    assert "Заявки по аккаунтам (Олеся)" in r_buy.text
    assert "Операционный отдел" in r_buy.text
    assert "Финансовые заявки" in r_buy.text

    r_dept = client.get("/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31")
    assert r_dept.status_code == 200
    assert "Soc Alpha" in r_dept.text
    assert "$250" in r_dept.text
    assert "Публичная ссылка" in r_dept.text
    assert "БМ" in r_dept.text
    assert "Фан пейдж" in r_dept.text
    assert "Результат" in r_dept.text
    assert "Выданы кабинеты 1-4" in r_dept.text
    assert "Выдача · соц" in r_dept.text
    assert "Выдача · фан пейдж" in r_dept.text
    assert "По виду рабочего аккаунта" in r_dept.text
    assert "Автик" in r_dept.text
    assert "лог" in r_dept.text
    assert "БМ+3" in r_dept.text

    # Legacy tab=dept redirects to tab=farm preserving query params
    r_redir = client.get("/requests?tab=dept&req_from=2026-12-01&req_to=2026-12-31", follow_redirects=False)
    assert r_redir.status_code == 303
    assert r_redir.headers["location"].startswith("/requests?")
    assert "tab=farm" in r_redir.headers["location"]
    assert "req_from=2026-12-01" in r_redir.headers["location"]

    r_fin = client.get("/requests?tab=finance")
    assert r_fin.status_code == 200
    assert "Финансовые заявки" in r_fin.text

    r_panel = client.get("/requests/panel?req_tab=farm&req_from=2026-12-01&req_to=2026-12-31")
    assert r_panel.status_code == 200
    assert 'id="farm-requests-requests"' in r_panel.text
    assert "Soc Alpha" in r_panel.text

    r_dash = client.get("/dashboard")
    assert r_dash.status_code == 200
    assert "Операционный отдел" in r_dash.text

    r_d = client.get("/d/ops?month=2026-12")
    assert r_d.status_code == 200
    assert "Soc Alpha" in r_d.text

    r_w = client.get("/w/ops?month=2026-12")
    assert r_w.status_code == 200
    assert "Soc Alpha" in r_w.text


def test_magic_link_create_read_filter_and_revoke(dept_ui_env):
    client, s, _dept = dept_ui_env
    _login(client)

    r_create = client.post(
        "/requests/share",
        data={"queue_key": "farm_requests", "label": "Stakeholders", "expires_days": "30", "next_url": "/requests?tab=farm"},
        follow_redirects=True,
    )
    assert r_create.status_code == 200
    assert "/s/requests/" in r_create.text

    # Extract raw token from rendered readonly input
    marker = 'value="http://localhost:8000/s/requests/'
    assert marker in r_create.text
    token = r_create.text.split(marker, 1)[1].split('"', 1)[0]

    # Logout and verify public read-only access
    client.post("/logout")
    r_pub = client.get(f"/s/requests/{token}?req_from=2026-12-01&req_to=2026-12-31")
    assert r_pub.status_code == 200
    assert "Soc Alpha" in r_pub.text
    assert "Только просмотр" in r_pub.text
    assert "/admin/users" not in r_pub.text
    assert "Публичная ссылка" not in r_pub.text
    assert r_pub.headers.get("x-robots-tag") == "noindex, nofollow"
    assert r_pub.headers.get("referrer-policy") == "no-referrer"

    r_pub_panel = client.get(f"/s/requests/{token}/panel?req_from=2026-12-01&req_to=2026-12-31")
    assert r_pub_panel.status_code == 200
    assert 'id="farm-requests-requests"' in r_pub_panel.text

    # Revoke and confirm immediate 404
    _login(client)
    link_row = s.query(RequestShareLink).first()
    assert link_row is not None
    client.post(f"/requests/share/{link_row.id}/revoke", data={"next_url": "/requests?tab=farm"})

    client.post("/logout")
    r_dead = client.get(f"/s/requests/{token}")
    assert r_dead.status_code == 404


def test_magic_link_available_on_all_tabs_and_buying_share_works(dept_ui_env):
    client, _s, _dept = dept_ui_env
    _login(client)

    for url in ("/requests", "/requests?tab=farm", "/requests?tab=finance"):
        resp = client.get(url)
        assert resp.status_code == 200
        assert "Публичная ссылка для просмотра (magic link)" in resp.text

    # Create a magic link for buying requests
    r_create = client.post(
        "/requests/share",
        data={"queue_key": "buying", "label": "Buying stakeholders", "expires_days": "30", "next_url": "/requests"},
        follow_redirects=True,
    )
    assert r_create.status_code == 200
    marker = 'value="http://localhost:8000/s/requests/'
    assert marker in r_create.text
    token = r_create.text.split(marker, 1)[1].split('"', 1)[0]

    client.post("/logout")
    r_pub = client.get(f"/s/requests/{token}?req_from=2026-12-01&req_to=2026-12-31")
    assert r_pub.status_code == 200
    assert "Заявки баинга" in r_pub.text
    assert "Замените прокси" in r_pub.text
    assert "Публичная ссылка" not in r_pub.text
    assert "/admin/users" not in r_pub.text

    r_panel = client.get(f"/s/requests/{token}/panel?req_from=2026-12-01&req_to=2026-12-31")
    assert r_panel.status_code == 200
    assert 'id="buying-requests"' in r_panel.text

    # Re-opening /requests as admin still displays the exact active URL and no legacy invite banner
    _login(client)
    r_again = client.get("/requests")
    assert r_again.status_code == 200
    assert f"http://localhost:8000/s/requests/{token}" in r_again.text
    assert "Ссылка без входа" not in r_again.text


def test_farmer_filter_lifecycle_and_ad_accounts_ledger(dept_ui_env, monkeypatch):
    from app.models import FarmAdAccount

    client, s, dept = dept_ui_env
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_TG_ID", "99")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_TG_ID", "88")

    t_sasha = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc).timestamp()
    sasha_req = FarmRequest(
        queue_key="farm_requests", department_id=dept.id, status="done", request_kind="issue_setup",
        requester_tg_id="20", requester_tg_chat_id="20", requester_name="Баер С",
        operator_tg_id="88", operator_name="Саша",
        tag="gamma", consumable_type="setup", priority="normal",
        needs_new_soc=True, ad_accounts_count=1,
        creation_data_json={"request_kind": "issue_setup", "tag": "gamma", "ad_accounts_count": 1},
        completion_data_json={"soc_name": "Sasha King", "bm_id": "BM-888", "ad_account_ids": "SASHA-777"},
        created_at=t_sasha, taken_at=t_sasha + 60, resolved_at=t_sasha + 600, updated_at=t_sasha + 600,
    )
    s.add(sasha_req)
    s.flush()
    s.add(FarmAdAccount(
        account_id="SASHA-777",
        request_id=sasha_req.id,
        social_name="Sasha King",
        bm_id="BM-888",
        card_number="4242424242424242",
        card_spend=26.24,
        card_spend_currency="$",
        card_spend_synced_at=t_sasha + 950,
        requester_tg_id="20",
        requester_name="Баер С",
        requester_tag="gamma",
        operator_tg_id="88",
        operator_name="Саша",
        status="banned",
        nocodb_raw_status="В бане",
        spend=321.5,
        farm_spend=45.0,
        spend_currency="$",
        nocodb_sync_status="synced",
        issued_at=t_sasha + 600,
        spend_synced_at=t_sasha + 900,
        updated_at=t_sasha + 900,
    ))
    s.commit()

    _login(client)
    r = client.get("/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31")
    assert r.status_code == 200
    assert "По фармерам" in r.text
    assert "Саша" in r.text
    assert "Выдача · сетап" in r.text
    assert "Реестр рекламных кабинетов" in r.text
    assert "SASHA-777" in r.text
    assert "4242424242424242" in r.text
    assert "$26.24" in r.text
    assert "Спенд по картам · реклама (eCards)" in r.text
    assert "<th>Карта</th>" in r.text
    assert "Спенд карта" in r.text
    assert "BM-888" in r.text
    assert "$321.5" in r.text
    assert "$45" in r.text

    # Filter by farmer (Sasha) + account search (also matches card number)
    r_op = client.get("/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31&dr_op=88&dr_kind=issue_setup&dr_acct_q=777")
    assert r_op.status_code == 200
    assert "SASHA-777" in r_op.text
    assert "Soc Alpha" not in r_op.text
    r_card = client.get("/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31&dr_acct_q=42424242")
    assert r_card.status_code == 200
    assert "SASHA-777" in r_card.text
    assert "4242424242424242" in r_card.text

    # Magic link view also renders the ledger and filters
    r_create = client.post(
        "/requests/share",
        data={"queue_key": "farm_requests", "label": "Full", "expires_days": "30", "next_url": "/requests?tab=farm"},
        follow_redirects=True,
    )
    marker = 'value="http://localhost:8000/s/requests/'
    token = r_create.text.split(marker, 1)[1].split('"', 1)[0]
    client.post("/logout")
    r_pub = client.get(f"/s/requests/{token}?req_from=2026-12-01&req_to=2026-12-31&dr_acct_q=SASHA-777")
    assert r_pub.status_code == 200
    assert 'data-theme="light"' in r_pub.text
    assert 'id="theme-toggle"' in r_pub.text
    assert "Тёмная тема" in r_pub.text
    assert "SASHA-777" in r_pub.text
    assert "Реестр рекламных кабинетов" in r_pub.text
    assert "По фармерам" in r_pub.text


def test_personal_share_link_scopes_data_and_hides_internal_fields(dept_ui_env):
    from app.models import FarmAdAccount
    from app.routers.requests_share import list_active_share_links
    from app.security import new_token

    client, s, dept = dept_ui_env
    t_a = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc).timestamp()
    t_b = datetime(2026, 12, 18, 11, 0, tzinfo=timezone.utc).timestamp()

    req_a = FarmRequest(
        queue_key="farm_requests", department_id=dept.id, status="done", request_kind="issue_account",
        requester_tg_id="101", requester_tg_chat_id="101", requester_name="Alice",
        operator_tg_id="99", operator_name="Егор",
        tag="alice-tag", consumable_type="avtik", priority="normal",
        ad_accounts_count=1, cost=42.5,
        creation_data_json={"request_kind": "issue_account", "tag": "alice-tag", "ad_accounts_count": 1},
        completion_data_json={"soc_name": "Alice King", "bm_id": "BM-ALICE", "ad_account_ids": "ACT-ALICE-1"},
        created_at=t_a, taken_at=t_a + 60, resolved_at=t_a + 600, updated_at=t_a + 600,
    )
    req_b = FarmRequest(
        queue_key="farm_requests", department_id=dept.id, status="done", request_kind="issue_account",
        requester_tg_id="202", requester_tg_chat_id="202", requester_name="Bob",
        operator_tg_id="88", operator_name="Саша",
        tag="bob-secret-tag", consumable_type="log", priority="normal",
        ad_accounts_count=1, cost=999.0,
        creation_data_json={"request_kind": "issue_account", "tag": "bob-secret-tag", "ad_accounts_count": 1},
        completion_data_json={"soc_name": "Bob King", "bm_id": "BM-BOB", "ad_account_ids": "ACT-BOB-9"},
        created_at=t_b, taken_at=t_b + 60, resolved_at=t_b + 600, updated_at=t_b + 600,
    )
    s.add_all([req_a, req_b])
    s.flush()
    s.add_all([
        FarmAdAccount(
            account_id="ACT-ALICE-1", request_id=req_a.id,
            social_name="Alice King", bm_id="BM-ALICE", card_number="5111222233334444",
            requester_tg_id="101", requester_name="Alice", requester_tag="alice-tag",
            operator_tg_id="99", operator_name="Егор",
            status="active", spend=500.25, farm_spend=77.77, spend_currency="$",
            nocodb_sync_status="failed", nocodb_sync_error="SECRET_SYNC_ERR",
            issued_at=t_a + 600, updated_at=t_a + 600,
        ),
        FarmAdAccount(
            account_id="ACT-BOB-9", request_id=req_b.id,
            social_name="Bob King", bm_id="BM-BOB",
            requester_tg_id="202", requester_name="Bob", requester_tag="bob-secret-tag",
            operator_tg_id="88", operator_name="Саша",
            status="banned", spend=8888.0, farm_spend=1234.0, spend_currency="$",
            nocodb_sync_status="synced",
            issued_at=t_b + 600, updated_at=t_b + 600,
        ),
    ])
    raw_token, token_hash = new_token()
    s.add(RequestShareLink(
        queue_key="farm_requests",
        requester_tg_id="101",
        label="Личная статистика: Alice",
        token_hash=token_hash,
        token_raw=raw_token,
        expires_at=None,
    ))
    s.commit()

    # Personal links must not show up in founder stakeholder list
    assert all(ln.requester_tg_id is None for ln in list_active_share_links(s, "farm_requests"))

    # Even if Alice passes Bob's tag/operator/account ID in query params, she sees only her own data
    r_page = client.get(
        f"/s/requests/{raw_token}?req_from=2026-12-01&req_to=2026-12-31"
        "&dr_tag=bob-secret-tag&dr_op=88&dr_acct_q=ACT-BOB-9"
    )
    assert r_page.status_code == 200
    body = r_page.text
    assert "Мои фарм-заявки" in body
    assert "Последние 3 месяца" in body
    assert "Bob" not in body
    assert "bob-secret-tag" not in body
    assert "8888" not in body
    assert "999" not in body
    # ACT-BOB-9 may be echoed in the search input/hint, but must never appear as a table row
    ledger_html = body.split('id="farm-ad-accounts-ledger"', 1)[1]
    assert "<td>" not in ledger_html or "ACT-BOB-9" not in ledger_html.split("<table", 1)[1]
    assert "Выданных рекламных кабинетов пока нет" in ledger_html
    # Internal fields must be hidden
    assert "Спенд фарм" not in body
    assert "77.77" not in body
    assert "По фармерам" not in body
    assert "По тэгам" not in body
    assert "Медиана времени решения" not in body
    assert "NocoDB" not in body
    assert "SECRET_SYNC_ERR" not in body
    assert "Публичная ссылка" not in body

    # Without the bogus account filter, Alice sees her own request, cost, ad account, and buyer spend
    r_own = client.get(f"/s/requests/{raw_token}?req_from=2026-12-01&req_to=2026-12-31")
    assert r_own.status_code == 200
    own_body = r_own.text
    assert "ACT-ALICE-1" in own_body
    assert "5111222233334444" in own_body
    assert "<th>Карта</th>" in own_body
    assert "Alice King" in own_body
    assert "BM-ALICE" in own_body
    assert "$42.5" in own_body
    assert "$500.25" in own_body
    assert "ACT-BOB-9" not in own_body
    assert "77.77" not in own_body

    # Same scoping applies on /panel endpoint
    r_panel = client.get(
        f"/s/requests/{raw_token}/panel?req_from=2026-12-01&req_to=2026-12-31&dr_tag=bob-secret-tag"
    )
    assert r_panel.status_code == 200
    assert "ACT-ALICE-1" in r_panel.text
    assert "ACT-BOB-9" not in r_panel.text
    assert "Спенд фарм" not in r_panel.text
    assert "По фармерам" not in r_panel.text


def test_ecards_sync_button_and_shared_card_total_dedup(dept_ui_env, monkeypatch):
    from app.models import FarmAdAccount
    from app.services import ecards_sync

    client, s, _dept = dept_ui_env
    monkeypatch.setattr(settings, "ECARDS_API_KEY", "test-key")
    s.add_all([
        FarmAdAccount(
            account_id="SH-1", card_number="5177467468580904", card_spend=26.24, card_spend_currency="$",
            requester_tg_id="1", requester_tag="t1", issued_at=100.0, updated_at=100.0,
        ),
        FarmAdAccount(
            account_id="SH-2", card_number="5177467468580904", card_spend=26.24, card_spend_currency="$",
            requester_tg_id="1", requester_tag="t1", issued_at=101.0, updated_at=101.0,
        ),
    ])
    s.commit()

    # Shared card must be counted once ($26.24, not $52.48) in total_card_spend.
    view = drs.build_farm_requests_view(s, queue_key="farm_requests", period="month", ref_date="2026-12")
    assert view["ad_accounts_view"]["total_card_spend"] == pytest.approx(26.24)
    assert view["ad_accounts_view"]["total_card_spend_label"] == "$26.24"

    called = {"ok": False}

    def fake_pull(_db):
        called["ok"] = True
        return {"cards_checked": 1, "cards_updated": 1, "cards_missing": 0, "cards_failed": 0, "accounts_updated": 2}

    monkeypatch.setattr(ecards_sync, "pull_card_spend", fake_pull)
    _login(client)
    r_page = client.get("/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31")
    assert r_page.status_code == 200
    assert "Обновить спенд карт (eCards)" in r_page.text

    r_sync = client.post(
        "/requests/ecards/sync",
        data={"next_url": "/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31"},
        follow_redirects=True,
    )
    assert r_sync.status_code == 200
    assert called["ok"] is True
    assert "eCards: проверено карт: 1, обновлено: 1." in r_sync.text


def test_farmer_created_off_bot_badge_rendered_in_ui(dept_ui_env):
    client, s, dept = dept_ui_env
    t_now = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc).timestamp()
    req = FarmRequest(
        queue_key="farm_requests", department_id=dept.id, status="in_progress",
        request_kind="issue_soc",
        requester_tg_id="101", requester_tg_chat_id="101", requester_name="Alice",
        operator_tg_id="88", operator_name="Саша",
        tag="alice-tag", consumable_type="soc", priority="normal",
        needs_new_soc=True, ad_accounts_count=1,
        creation_data_json={
            "request_kind": "issue_soc",
            "tag": "alice-tag",
            "ad_accounts_count": 1,
            "created_by_operator": True,
            "created_by_operator_tg_id": "88",
            "created_by_operator_name": "Саша",
            "on_behalf_requester_tg_id": "101",
            "on_behalf_requester_name": "Alice",
        },
        completion_data_json={},
        created_at=t_now, taken_at=t_now, updated_at=t_now,
    )
    s.add(req)
    s.commit()

    _login(client)
    r = client.get("/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31")
    assert r.status_code == 200
    assert "Вне бота" in r.text
    assert "Создано фармером Саша (вне бота)" in r.text


def test_manual_ad_account_card_edit_and_readonly_shares(dept_ui_env, monkeypatch):
    from app.models import FarmAdAccount
    from app.services import ecards_sync

    client, s, dept = dept_ui_env
    monkeypatch.setattr(settings, "ECARDS_API_KEY", "test-key")
    t_now = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc).timestamp()
    req = FarmRequest(
        queue_key="farm_requests", department_id=dept.id, status="done",
        request_kind="issue_setup",
        requester_tg_id="101", requester_tg_chat_id="101", requester_name="Alice",
        operator_tg_id="88", operator_name="Саша",
        tag="alice-tag", consumable_type="setup", priority="normal",
        needs_new_soc=True, ad_accounts_count=1,
        creation_data_json={"request_kind": "issue_setup", "tag": "alice-tag", "ad_accounts_count": 1},
        completion_data_json={"soc_name": "Soc Edit", "bm_id": "BM-1", "ad_account_ids": "EDIT-1"},
        created_at=t_now, taken_at=t_now, resolved_at=t_now, updated_at=t_now,
    )
    s.add(req)
    s.flush()
    acct = FarmAdAccount(
        account_id="EDIT-1", request_id=req.id, social_name="Soc Edit", bm_id="BM-1",
        card_number="", requester_tg_id="101", requester_tag="alice-tag",
        operator_tg_id="88", operator_name="Саша", issued_at=t_now, updated_at=t_now,
    )
    s.add(acct)
    s.commit()

    synced_cards: list[set[str]] = []

    def fake_pull(db_session, *, card_numbers=None):
        synced_cards.append(set(card_numbers or ()))
        for row in db_session.query(FarmAdAccount).filter(FarmAdAccount.card_number.in_(card_numbers or ())):
            row.card_spend = 42.5
            row.card_spend_currency = "$"
        db_session.commit()
        return {"cards_checked": 1, "cards_updated": 1, "cards_missing": 0, "cards_failed": 0, "accounts_updated": 1}

    monkeypatch.setattr(ecards_sync, "pull_card_spend", fake_pull)
    _login(client)

    # Farm tab shows full card text with pencil edit toggle and hidden edit form for authenticated user.
    r_page = client.get("/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31")
    assert r_page.status_code == 200
    assert 'req-card-edit-btn' in r_page.text
    assert f'action="/requests/ad-accounts/{acct.id}/card" class="req-card-form" hidden' in r_page.text
    assert '>Сохранить</button>' not in r_page.text

    # Invalid card rejected without saving.
    r_bad = client.post(
        f"/requests/ad-accounts/{acct.id}/card",
        data={"card_number": "1234", "next_url": "/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31"},
        follow_redirects=True,
    )
    assert r_bad.status_code == 200
    assert "от 13 до 19 цифр" in r_bad.text
    s.expire_all()
    assert s.get(FarmAdAccount, acct.id).card_number == ""

    # Valid card saves, updates FarmRequest JSON, and triggers eCards pull for that card.
    r_ok = client.post(
        f"/requests/ad-accounts/{acct.id}/card",
        data={"card_number": "5177 4674-6858 0904", "next_url": "/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31"},
        follow_redirects=True,
    )
    assert r_ok.status_code == 200
    assert "5177467468580904" in r_ok.text
    assert "$42.5" in r_ok.text
    assert synced_cards == [{"5177467468580904"}]
    s.expire_all()
    updated_acct = s.get(FarmAdAccount, acct.id)
    assert updated_acct.card_number == "5177467468580904"
    assert updated_acct.card_spend == pytest.approx(42.5)
    updated_req = s.get(FarmRequest, req.id)
    assert updated_req.completion_data_json["ad_account_cards"] == [
        {"account_id": "EDIT-1", "card_number": "5177467468580904"}
    ]

    # Public share link renders read-only card number without edit form.
    r_create = client.post(
        "/requests/share",
        data={"queue_key": "farm_requests", "label": "RO", "expires_days": "30", "next_url": "/requests?tab=farm"},
        follow_redirects=True,
    )
    marker = 'value="http://localhost:8000/s/requests/'
    token = r_create.text.split(marker, 1)[1].split('"', 1)[0]
    client.post("/logout")
    r_pub = client.get(f"/s/requests/{token}?req_from=2026-12-01&req_to=2026-12-31")
    assert r_pub.status_code == 200
    assert "5177467468580904" in r_pub.text
    assert "/requests/ad-accounts/" not in r_pub.text

    # Clearing card resets spend and cached eCards ID.
    _login(client)
    r_clear = client.post(
        f"/requests/ad-accounts/{acct.id}/card",
        data={"card_number": "", "next_url": "/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31"},
        follow_redirects=True,
    )
    assert r_clear.status_code == 200
    assert "очищена" in r_clear.text
    s.expire_all()
    cleared = s.get(FarmAdAccount, acct.id)
    assert cleared.card_number == ""
    assert cleared.card_spend is None
    assert cleared.ecards_card_id is None


def test_inline_cost_edit_ajax_and_readonly_shares(dept_ui_env):
    client, s, _dept = dept_ui_env
    done_req = s.query(FarmRequest).filter(FarmRequest.status == "done", FarmRequest.tag == "alpha").one()
    new_req = s.query(FarmRequest).filter(FarmRequest.status == "new").one()

    _login(client)

    # Farm tab renders pencil edit button and hidden form for done requests only.
    r_page = client.get("/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31")
    assert r_page.status_code == 200
    assert "req-cost-edit-btn" in r_page.text
    assert f'action="/requests/farm/{done_req.id}/cost" class="req-cost-form" hidden novalidate' in r_page.text
    assert f'action="/requests/farm/{new_req.id}/cost"' not in r_page.text

    # AJAX empty / invalid cost rejected with 400 JSON without mutating DB.
    for bad in ("", "   ", "abc", "-15"):
        r_bad = client.post(
            f"/requests/farm/{done_req.id}/cost",
            data={"cost": bad},
            headers={"X-Requested-With": "fetch", "Accept": "application/json"},
        )
        assert r_bad.status_code == 400
        payload = r_bad.json()
        assert payload["ok"] is False
        assert payload["error"]
    s.expire_all()
    assert s.get(FarmRequest, done_req.id).cost == pytest.approx(200.0)

    # Non-done request rejected with 400 JSON.
    r_new = client.post(
        f"/requests/farm/{new_req.id}/cost",
        data={"cost": "50"},
        headers={"X-Requested-With": "fetch", "Accept": "application/json"},
    )
    assert r_new.status_code == 400
    assert r_new.json()["ok"] is False

    # Missing request returns 404 JSON.
    r_missing = client.post(
        "/requests/farm/999999/cost",
        data={"cost": "50"},
        headers={"X-Requested-With": "fetch", "Accept": "application/json"},
    )
    assert r_missing.status_code == 404
    assert r_missing.json()["ok"] is False

    # Valid AJAX update saves both req.cost and completion_data_json["cost"] and returns JSON.
    r_ok = client.post(
        f"/requests/farm/{done_req.id}/cost",
        data={"cost": "$ 125,50"},
        headers={"X-Requested-With": "fetch", "Accept": "application/json"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json() == {
        "ok": True,
        "id": done_req.id,
        "cost": 125.5,
        "cost_label": "$125.5",
        "cost_input": "125.5",
    }
    s.expire_all()
    updated = s.get(FarmRequest, done_req.id)
    assert updated.cost == pytest.approx(125.5)
    assert updated.completion_data_json["cost"] == pytest.approx(125.5)

    # Stats endpoint reflects updated total ($125.5 + $50 = $175.5).
    r_panel = client.get("/requests/panel?req_tab=farm&req_from=2026-12-01&req_to=2026-12-31")
    assert r_panel.status_code == 200
    assert "$175.5" in r_panel.text

    # Plain form submission fallback redirects 303 and updates cost (including zero).
    r_form = client.post(
        f"/requests/farm/{done_req.id}/cost",
        data={"cost": "0", "next_url": "/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31"},
        follow_redirects=False,
    )
    assert r_form.status_code == 303
    s.expire_all()
    assert s.get(FarmRequest, done_req.id).cost == 0.0
    assert s.get(FarmRequest, done_req.id).completion_data_json["cost"] == 0.0

    # Public share link is read-only (no cost edit form).
    r_create = client.post(
        "/requests/share",
        data={"queue_key": "farm_requests", "label": "RO Cost", "expires_days": "30", "next_url": "/requests?tab=farm"},
        follow_redirects=True,
    )
    marker = 'value="http://localhost:8000/s/requests/'
    token = r_create.text.split(marker, 1)[1].split('"', 1)[0]
    client.post("/logout")
    r_pub = client.get(f"/s/requests/{token}?req_from=2026-12-01&req_to=2026-12-31")
    assert r_pub.status_code == 200
    assert "/requests/farm/" not in r_pub.text
    assert "req-cost-edit-btn" not in r_pub.text

    # Unauthenticated/guest cannot POST cost edit.
    r_unauth = client.post(
        f"/requests/farm/{done_req.id}/cost",
        data={"cost": "10"},
        headers={"X-Requested-With": "fetch", "Accept": "application/json"},
        follow_redirects=False,
    )
    assert r_unauth.status_code == 401
    assert r_unauth.json()["ok"] is False
    # Employee cannot edit cost either.
    _login(client, "emp@x.io")
    r_emp = client.post(
        f"/requests/farm/{done_req.id}/cost",
        data={"cost": "10"},
        headers={"X-Requested-With": "fetch", "Accept": "application/json"},
        follow_redirects=False,
    )
    assert r_emp.status_code == 403
    assert r_emp.json()["ok"] is False


def test_manual_create_all_entities_and_ui_sticky_honesty(dept_ui_env):
    import json
    from app.models import FarmAdAccount, FarmSocialAccount

    client, s, _dept = dept_ui_env
    hdrs = {"X-Requested-With": "fetch", "Accept": "application/json"}

    # Unauthenticated & employee blocked from all manual creation endpoints.
    for ep in ("/requests/farm/create", "/requests/ad-accounts/create", "/requests/social-accounts/create"):
        r_unauth = client.post(ep, data={"tag": "x"}, headers=hdrs)
        assert r_unauth.status_code == 401
    _login(client, "emp@x.io")
    for ep in ("/requests/farm/create", "/requests/ad-accounts/create", "/requests/social-accounts/create"):
        r_emp = client.post(ep, data={"tag": "x"}, headers=hdrs)
        assert r_emp.status_code == 403

    _login(client, "admin@x.io")

    # Farm page renders sticky tables, modal opener, and dialog.
    r_page = client.get("/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31")
    assert r_page.status_code == 200
    assert "data-sticky-table" in r_page.text
    assert "req-col-sticky" in r_page.text
    assert "data-farm-clamp" in r_page.text
    assert 'id="farm-create-dialog"' in r_page.text
    assert "data-open-farm-modal=\"request\"" in r_page.text
    assert "+ Кабинет" in r_page.text

    # 1. Social account created directly.
    r_soc = client.post(
        "/requests/social-accounts/create",
        data={"name": "Web King 1", "bm_id": "BM-WEB-1", "owner_tag": "webtag"},
        headers=hdrs,
    )
    assert r_soc.status_code == 200
    assert r_soc.json()["ok"] is True
    soc_row = s.query(FarmSocialAccount).filter(FarmSocialAccount.name == "Web King 1").one()
    assert soc_row.bm_id == "BM-WEB-1"
    assert soc_row.owner_tag == "webtag"

    # 2. Direct ad account creation (+ duplicate & bad card rejected).
    r_bad_card = client.post(
        "/requests/ad-accounts/create",
        data={"account_id": "WEB-ACCT-BAD", "card_number": "123", "requester_tag": "webtag"},
        headers=hdrs,
    )
    assert r_bad_card.status_code == 400
    r_acct = client.post(
        "/requests/ad-accounts/create",
        data={
            "account_id": "WEB-ACCT-1",
            "card_number": "4242 4242 4242 4242",
            "social_account_id": str(soc_row.id),
            "requester_tag": "webtag",
            "requester_name": "Web Buyer",
            "status": "active",
            "spend": "120.5",
            "farm_spend": "15",
            "issued_date": "2026-12-20",
        },
        headers=hdrs,
    )
    assert r_acct.status_code == 200
    assert r_acct.json()["ok"] is True
    acct_row = s.query(FarmAdAccount).filter(FarmAdAccount.account_id == "WEB-ACCT-1").one()
    assert acct_row.social_name == "Web King 1"
    assert acct_row.bm_id == "BM-WEB-1"
    assert acct_row.spend == pytest.approx(120.5)
    assert acct_row.farm_spend == pytest.approx(15.0)
    assert acct_row.card_number == "4242424242424242"

    r_dup = client.post(
        "/requests/ad-accounts/create",
        data={"account_id": "web-acct-1", "requester_tag": "webtag"},
        headers=hdrs,
    )
    assert r_dup.status_code == 400

    # Unsynced ad account honestly shows default status indicator in admin view.
    r_ledger = client.get("/requests?tab=farm&req_from=2026-12-01&req_to=2026-12-31")
    assert "WEB-ACCT-1" in r_ledger.text
    assert "по умолч." in r_ledger.text

    # 3. Unban is rejected cleanly.
    r_unban = client.post(
        "/requests/farm/create",
        data={"request_kind": "unban", "tag": "webtag"},
        headers=hdrs,
    )
    assert r_unban.status_code == 400
    assert "в разработке" in r_unban.json()["error"]

    # 4. Standard request (new).
    r_std = client.post(
        "/requests/farm/create",
        data={
            "request_kind": "standard",
            "initial_status": "new",
            "tag": "webtag",
            "requester_name": "Web Buyer",
            "consumable_type": "avtik",
            "ad_accounts_count": "2",
            "needs_new_soc": "1",
            "needs_new_bm": "1",
            "tz_currency": "UTC+0 USD",
            "priority": "urgent",
            "created_at_date": "2026-12-21",
        },
        headers=hdrs,
    )
    assert r_std.status_code == 200
    std_req = s.get(FarmRequest, r_std.json()["id"])
    assert std_req.status == "new"
    assert std_req.priority == "urgent"
    assert std_req.consumable_type == "avtik"
    assert std_req.creation_data_json["created_by_operator"] is True

    # 5. Validation error on status='done' leaves no half-created request behind.
    before_cnt = s.query(FarmRequest).count()
    r_bad_done = client.post(
        "/requests/farm/create",
        data={
            "request_kind": "issue_setup",
            "initial_status": "done",
            "tag": "webtag",
            "ad_accounts_count": "1",
            "done_soc_name": "Setup Soc",
            "done_bm_id": "BM-SETUP-1",
            "done_cards_json": "[]",
            "done_cost": "100",
        },
        headers=hdrs,
    )
    assert r_bad_done.status_code == 400
    assert s.query(FarmRequest).count() == before_cnt

    # 6. issue_setup completed immediately creates social + ad account.
    r_setup = client.post(
        "/requests/farm/create",
        data={
            "request_kind": "issue_setup",
            "initial_status": "done",
            "tag": "webtag",
            "ad_accounts_count": "1",
            "created_at_date": "2026-12-22",
            "done_soc_name": "Setup Soc 99",
            "done_bm_id": "BM-99",
            "done_cards_json": json.dumps([{"account_id": "SETUP-99", "card_number": "5111222233334444"}]),
            "done_cost": "85.5",
            "done_result": "Готово",
        },
        headers=hdrs,
    )
    assert r_setup.status_code == 200
    assert s.query(FarmAdAccount).filter(FarmAdAccount.account_id == "SETUP-99").one().bm_id == "BM-99"
    assert s.query(FarmSocialAccount).filter(FarmSocialAccount.name == "Setup Soc 99").one().bm_id == "BM-99"

    # 7. issue_soc, issue_bm, issue_account, issue_fan_page all work end-to-end.
    r_isoc = client.post(
        "/requests/farm/create",
        data={
            "request_kind": "issue_soc", "initial_status": "done", "tag": "webtag",
            "ad_accounts_count": "2", "done_soc_names": "Soc-One, Soc-Two", "done_cost": "20",
        },
        headers=hdrs,
    )
    assert r_isoc.status_code == 200
    assert s.query(FarmSocialAccount).filter(FarmSocialAccount.name == "Soc-Two").count() == 1

    r_ibm = client.post(
        "/requests/farm/create",
        data={
            "request_kind": "issue_bm", "initial_status": "done", "tag": "webtag",
            "social_account_id": str(soc_row.id), "ad_accounts_count": "1",
            "done_bm_ids": "BM-NEW-777", "done_cost": "30",
        },
        headers=hdrs,
    )
    assert r_ibm.status_code == 200

    r_iacc = client.post(
        "/requests/farm/create",
        data={
            "request_kind": "issue_account", "initial_status": "done", "tag": "webtag",
            "social_account_id": str(soc_row.id), "ad_accounts_count": "1",
            "done_cards_json": json.dumps([{"account_id": "CAB-777", "card_number": "4111111111111111"}]),
            "done_cost": "40",
        },
        headers=hdrs,
    )
    assert r_iacc.status_code == 200
    assert s.query(FarmAdAccount).filter(FarmAdAccount.account_id == "CAB-777").count() == 1

    r_ifp = client.post(
        "/requests/farm/create",
        data={
            "request_kind": "issue_fan_page", "initial_status": "done", "tag": "webtag",
            "social_account_id": str(soc_row.id), "ad_accounts_count": "1",
            "done_fan_page_ids": "FP-123", "done_cost": "10",
        },
        headers=hdrs,
    )
    assert r_ifp.status_code == 200
    assert s.get(FarmRequest, r_ifp.json()["id"]).completion_data_json["fan_page_ids"] == ["FP-123"]

    # Public share link never renders manual creation modal or buttons.
    r_share = client.post(
        "/requests/share",
        data={"queue_key": "farm_requests", "label": "RO Modal", "expires_days": "30", "next_url": "/requests?tab=farm"},
        follow_redirects=True,
    )
    token = r_share.text.split('value="http://localhost:8000/s/requests/', 1)[1].split('"', 1)[0]
    client.post("/logout")
    r_pub = client.get(f"/s/requests/{token}?req_from=2026-12-01&req_to=2026-12-31")
    assert r_pub.status_code == 200
    assert "farm-create-dialog" not in r_pub.text
    assert "data-open-farm-modal" not in r_pub.text
    assert "+ Кабинет" not in r_pub.text


