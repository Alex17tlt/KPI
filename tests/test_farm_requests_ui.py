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

    r_dept = client.get("/requests?tab=dept&req_from=2026-12-01&req_to=2026-12-31")
    assert r_dept.status_code == 200
    assert "Soc Alpha" in r_dept.text
    assert "$250" in r_dept.text
    assert "Публичная ссылка" in r_dept.text
    assert "БМ" in r_dept.text
    assert "Фан пейдж" in r_dept.text
    assert "Выдача · соц" in r_dept.text
    assert "Выдача · фан пейдж" in r_dept.text
    assert "По виду рабочего аккаунта" in r_dept.text
    assert "Автик" in r_dept.text
    assert "лог" in r_dept.text
    assert "БМ+3" in r_dept.text

    r_fin = client.get("/requests?tab=finance")
    assert r_fin.status_code == 200
    assert "Финансовые заявки" in r_fin.text

    r_panel = client.get("/requests/panel?req_tab=dept&req_from=2026-12-01&req_to=2026-12-31")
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
        data={"queue_key": "farm_requests", "label": "Stakeholders", "expires_days": "30", "next_url": "/requests?tab=dept"},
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
    client.post(f"/requests/share/{link_row.id}/revoke", data={"next_url": "/requests?tab=dept"})

    client.post("/logout")
    r_dead = client.get(f"/s/requests/{token}")
    assert r_dead.status_code == 404


def test_magic_link_available_on_all_tabs_and_buying_share_works(dept_ui_env):
    client, _s, _dept = dept_ui_env
    _login(client)

    for url in ("/requests", "/requests?tab=dept", "/requests?tab=finance"):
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
    r = client.get("/requests?tab=dept&req_from=2026-12-01&req_to=2026-12-31")
    assert r.status_code == 200
    assert "По фармерам" in r.text
    assert "Саша" in r.text
    assert "Выдача · сетап" in r.text
    assert "Реестр рекламных кабинетов" in r.text
    assert "SASHA-777" in r.text
    assert "BM-888" in r.text
    assert "$321.5" in r.text
    assert "$45" in r.text

    # Filter by farmer (Sasha) + account search
    r_op = client.get("/requests?tab=dept&req_from=2026-12-01&req_to=2026-12-31&dr_op=88&dr_kind=issue_setup&dr_acct_q=777")
    assert r_op.status_code == 200
    assert "SASHA-777" in r_op.text
    assert "Soc Alpha" not in r_op.text

    # Magic link view also renders the ledger and filters
    r_create = client.post(
        "/requests/share",
        data={"queue_key": "farm_requests", "label": "Full", "expires_days": "30", "next_url": "/requests?tab=dept"},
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
