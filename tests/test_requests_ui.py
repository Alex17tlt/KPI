"""Tests for the buying-requests visual overview, /requests page, name caching, and duration formatting."""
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
from app.models import AccountRequest, Department, User
from app.rules import load_template
from app.security import hash_password
from app.services import slack_requests as sr
from app.web import _dur


@pytest.fixture()
def ui_env(monkeypatch):
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    maker = sessionmaker(bind=eng)
    s = maker()

    other_dept = Department(
        slug="finance", name="Финансы", kpi_holder="Даниил",
        rules_json=load_template("finance_notion5").model_dump(mode="json"),
    )
    acc_dept = Department(
        slug="akkaunting", name="Аккаунтинг", kpi_holder="Олеся",
        rules_json=load_template("accounting_olesya").model_dump(mode="json"),
    )
    s.add_all([other_dept, acc_dept])
    s.flush()

    s.add_all([
        User(email="admin@x.io", password_hash=hash_password("pass-word-1"), role="admin", status="active",
             full_name="Админ"),
        User(email="founder@x.io", password_hash=hash_password("pass-word-1"), role="founder", status="active",
             full_name="Фаундер"),
        User(email="fin@x.io", password_hash=hash_password("pass-word-1"), role="employee", status="active",
             department_id=other_dept.id, full_name="Даниил"),
        User(email="viewer@x.io", password_hash=hash_password("pass-word-1"), role="viewer", status="active",
             full_name="Наблюдатель"),
    ])

    t_day = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc).timestamp()   # 13:00 MSK
    t_week = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc).timestamp()   # Mon
    t_month = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc).timestamp()

    s.add_all([
        AccountRequest(channel_id="C1", ts="1", requester_id="UB1", handler_id="UW1",
                       text="Замените прокси", created_at=t_day, first_response_at=t_day + 180,
                       resolved_at=t_day + 900, resolved_by="phrase"),
        AccountRequest(channel_id="C2", ts="2", requester_id="UB2", handler_id="UW2",
                       text="Нужен бан", created_at=t_week, first_response_at=t_week + 300,
                       resolved_at=t_week + 3600, resolved_by="llm"),
        AccountRequest(channel_id="C1", ts="3", requester_id="UB1", handler_id=None,
                       text="Селфи по аккаунту", created_at=t_month, resolved_at=None,
                       open_reason="Сотрудник ещё не ответил в треде"),
    ])
    s.commit()

    # Reset name caches and stub Slack tokens off
    monkeypatch.setattr(settings, "SLACK_BOT_TOKEN", "")
    monkeypatch.setattr(settings, "SLACK_WORKER_IDS", frozenset({"UW1", "UW2"}))
    monkeypatch.setattr(settings, "REQUESTS_INVITE_SECRET", "test-requests-invite-secret")
    monkeypatch.setattr(sr, "_channel_names_cache", {"C1": "#группа-nzd", "C2": "#группа-rdp"})
    monkeypatch.setattr(sr, "_channel_names_expires", 9e12)
    monkeypatch.setattr(sr, "_user_names_cache", {"UW1": "Олеся", "UW2": "Иван", "UB1": "Баер 1", "UB2": "Баер 2"})
    monkeypatch.setattr(sr, "_user_names_expires", {"UW1": 9e12, "UW2": 9e12, "UB1": 9e12, "UB2": 9e12})
    monkeypatch.setattr(sr, "_users_scope_blocked_until", 0.0)

    def override():
        ss = maker()
        try:
            yield ss
        finally:
            ss.close()

    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        yield c, s
    s.close()
    app.dependency_overrides.pop(get_db, None)


def _login(c, email):
    assert c.post("/login", data={"email": email, "password": "pass-word-1"}, follow_redirects=False).status_code == 303


def test_dur_filter():
    assert _dur(None) == "—"
    assert _dur(0) == "0 мин"
    assert _dur(25) == "<1 мин"
    assert _dur(900) == "15 мин"
    assert _dur(3600) == "1 ч"
    assert _dur(4500) == "1 ч 15 мин"
    assert _dur(90000) == "1 д 1 ч"


def test_requests_page_access_control(ui_env):
    client, _s = ui_env
    unauth = client.get("/requests", follow_redirects=False)
    assert unauth.status_code == 403
    assert "Нужна ссылка-приглашение" in unauth.text
    assert "/login?next=/requests" in unauth.text

    # Regular employee without magic link is denied and does not see the nav link
    _login(client, "fin@x.io")
    denied = client.get("/requests?req_period=month&req_date=2026-12", follow_redirects=False)
    assert denied.status_code == 403
    assert "Нужна ссылка-приглашение" in denied.text
    assert 'href="/requests"' not in denied.text
    assert "/login?next=/requests" not in denied.text

    # Viewer sees nav link and has full access without seeing accounting salary/bonus
    client.cookies.clear()
    _login(client, "viewer@x.io")
    resp = client.get("/requests?req_period=month&req_date=2026-12")
    assert resp.status_code == 200
    body = resp.text
    assert 'href="/requests"' in body
    assert "Заявки по аккаунтам (Олеся)" in body
    assert "Подробная статистика по заявкам" in body
    assert '<details class="card req-panel" id="buying-requests" open' in body
    assert "Среднее время решения" in body
    assert "Медиана решения" not in body
    assert "Первый ответ (среднее)" not in body
    assert 'href="#unresolved-requests"' in body
    assert "Сейчас в работе" in body
    assert "#группа-nzd" in body and "#группа-rdp" in body
    chats_html = body.split("Кол-во заявок по чатам", 1)[1].split("Нерешенные задачи", 1)[0]
    assert "решено" not in chats_html
    assert "1 в работе" in chats_html
    nzd_row = chats_html.split("#группа-nzd", 1)[1].split("</li>", 1)[0]
    rdp_row = chats_html.split("#группа-rdp", 1)[1].split("</li>", 1)[0]
    assert "1 в работе" in nzd_row
    assert "в работе" not in rdp_row
    assert "Олеся" in body and "Иван" in body
    assert "80 000" not in body and "0,25%" not in body
    assert "Выполнение заявок баинга" not in body
    assert "Запрошено" not in body  # no fake % fulfilled

    # Regular employee WITH magic link can view only the buying tab
    client.cookies.clear()
    _login(client, "fin@x.io")
    invited = client.get(
        "/requests?invite=test-requests-invite-secret&req_period=month&req_date=2026-12",
        follow_redirects=False,
    )
    assert invited.status_code == 303
    assert "kpi_requests_guest" in invited.cookies
    emp_page = client.get("/requests?req_period=month&req_date=2026-12")
    assert emp_page.status_code == 200
    assert "Заявки баинга" in emp_page.text
    assert 'href="/requests"' not in emp_page.text
    assert client.get("/requests?tab=farm", follow_redirects=False).status_code == 403
    assert client.get("/requests?tab=dept", follow_redirects=False).status_code == 403
    assert client.get("/requests?tab=finance", follow_redirects=False).status_code == 403
    assert client.get("/requests/panel?req_tab=farm", follow_redirects=False).status_code == 403
    assert client.get("/requests/panel?req_tab=dept", follow_redirects=False).status_code == 403


def test_requests_page_filters_by_period_channel_and_handler(ui_env):
    client, _s = ui_env
    _login(client, "admin@x.io")

    day = client.get("/requests?req_period=day&req_date=2026-12-16").text
    assert "Замените прокси" in day
    assert "Нужен бан" not in day
    assert "15 мин" in day

    week = client.get("/requests?req_period=week&req_date=2026-12-16").text
    assert "Замените прокси" in week
    assert "Нужен бан" in week

    by_chan = client.get("/requests?req_period=month&req_date=2026-12&req_channel=C2").text
    assert "Нужен бан" in by_chan
    assert "Замените прокси" not in by_chan
    assert "Селфи по аккаунту" not in by_chan

    by_handler = client.get("/requests?req_period=month&req_date=2026-12&req_handler=UW1").text
    assert "Замените прокси" in by_handler
    assert "Нужен бан" not in by_handler


def test_speed_chart_and_handler_rows_show_median_as_average(ui_env):
    client, s = ui_env
    t_day = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc).timestamp()
    s.add_all([
        AccountRequest(channel_id="C1", ts="4", requester_id="UB1", handler_id="UW1",
                       text="Средняя заявка", created_at=t_day + 10, first_response_at=t_day + 70,
                       resolved_at=t_day + 1510, resolved_by="llm"),
        AccountRequest(channel_id="C1", ts="5", requester_id="UB1", handler_id="UW1",
                       text="Долгая заявка", created_at=t_day + 20, first_response_at=t_day + 80,
                       resolved_at=t_day + 3020, resolved_by="llm"),
    ])
    s.commit()
    _login(client, "admin@x.io")

    body = client.get("/requests?req_period=day&req_date=2026-12-16").text
    assert 'data-tip-val="25 мин"' in body
    assert 'class="req-val">25 мин</text>' in body
    handler_html = body.split("Кто выполняет сколько заявок", 1)[1].split("Кол-во заявок по чатам", 1)[0]
    assert "ср. 25 мин" in handler_html
    assert "ср. 30 мин" not in handler_html


def test_user_name_lookup_handles_missing_scope_gracefully(monkeypatch):
    class MissingScopeResp:
        def get(self, key, default=None):
            return "missing_scope" if key == "error" else default

    class MissingScopeErr(Exception):
        response = MissingScopeResp()

    calls = {"n": 0}

    class FakeClient:
        def users_info(self, user):
            calls["n"] += 1
            raise MissingScopeErr("missing_scope")

    monkeypatch.setattr(sr, "_user_names_cache", {})
    monkeypatch.setattr(sr, "_user_names_expires", {})
    monkeypatch.setattr(sr, "_users_scope_blocked_until", 0.0)

    res = sr.resolve_user_names(["U1", "U2"], client=FakeClient(), now=1000.0)
    assert res == {"U1": "U1", "U2": "U2"}
    assert calls["n"] == 1  # stopped immediately on missing_scope

    # Subsequent call within TTL does not hit Slack again
    res2 = sr.resolve_user_names(["U1", "U2"], client=FakeClient(), now=1100.0)
    assert res2 == {"U1": "U1", "U2": "U2"}
    assert calls["n"] == 1


def test_requests_panel_endpoint_and_unresolved_block(ui_env):
    client, _s = ui_env
    _login(client, "fin@x.io")
    assert client.get(
        "/requests/panel?req_period=month&req_date=2026-12"
    ).status_code == 403

    client.cookies.clear()
    _login(client, "viewer@x.io")

    resp = client.get(
        "/requests/panel?req_period=month&req_date=2026-12&req_base=https://evil.example&req_month=2026-12"
    )
    assert resp.status_code == 200
    body = resp.text
    assert "<!doctype html>" not in body.lower()  # fragment only
    assert 'data-req-base="/requests"' in body   # unsafe base sanitized
    assert "Подробная статистика по заявкам" in body
    assert '<details class="card req-panel" id="buying-requests" open' in body
    assert 'class="req-panel-body"' in body
    assert 'id="unresolved-requests"' in body
    assert "Нерешенные задачи" in body
    assert 'class="req-unresolved-fold"' in body
    unresolved_html = body.split('id="unresolved-requests"', 1)[1].split('id="recent-requests"', 1)[0]
    assert "Селфи по аккаунту" in unresolved_html
    assert "Замените прокси" not in unresolved_html  # already resolved
    assert "Почему не решено" in unresolved_html
    assert "Сотрудник ещё не ответил в треде" in unresolved_html
    assert "Повторная проверка статусов выполняется каждые" in unresolved_html
    assert "30 мин" in unresolved_html
    assert 'class="req-info-note"' in unresolved_html
    assert unresolved_html.find('class="req-info-note"') < unresolved_html.find("req-unresolved-table")
    assert 'href="slack://channel?team=T09T15BDACQ&amp;id=C1&amp;message=3"' in unresolved_html
    assert "Открыть" in unresolved_html
    slack_at = unresolved_html.find('href="slack://channel?team=T09T15BDACQ&amp;id=C1&amp;message=3"')
    text_at = unresolved_html.find("Селфи по аккаунту")
    assert 0 <= slack_at < text_at
    assert "Медиана" not in body
    assert "мед." not in body
    assert "Первый ответ (среднее)" not in body
    assert 'href="#unresolved-requests"' in body
    recent_html = body.split('id="recent-requests"', 1)[1]
    assert "Почему не решено" in recent_html
    assert "Сотрудник ещё не ответил в треде" in recent_html
    assert 'href="slack://channel?team=T09T15BDACQ&amp;id=C1&amp;message=3"' in recent_html
    assert "Открыть" in recent_html


def test_recording_start_marker_and_recheck_interval_from_config(ui_env, monkeypatch):
    client, s = ui_env
    _login(client, "admin@x.io")
    monkeypatch.setattr(settings, "SLACK_BACKFILL_DAYS", 10)
    monkeypatch.setattr(settings, "SLACK_THREAD_CHECK_INTERVAL_SECONDS", 900)

    # Earliest fixture request is 2026-12-03 09:00 UTC = 12:00 MSK
    fixed_now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    rv = sr.build_requests_view(s, period="month", ref_date="2026-12", now=fixed_now)
    assert rv["backfill_days"] == 10
    assert rv["recording_start_label"] == "03.12.2026"
    assert "03.12.2026" in rv["recording_start_hint"]
    assert "История заявок сохраняется" in rv["recording_start_hint"]
    assert rv["volume_chart"]["start_marker"] is not None
    assert rv["volume_chart"]["start_marker"]["label"] == "с 03.12"
    assert rv["recheck_interval_seconds"] == 900

    # When viewing a month before the first stored request, no SVG marker is drawn, but label/hint remain
    rv_old = sr.build_requests_view(s, period="month", ref_date="2026-11", now=fixed_now)
    assert rv_old["recording_start_label"] == "03.12.2026"
    assert rv_old["volume_chart"]["start_marker"] is None

    # Panel HTML renders the info mark, tooltip, start badge, and configured recheck interval
    body = client.get("/requests/panel?req_period=month&req_date=2026-12").text
    assert 'aria-label="Начало записи заявок"' in body
    assert 'class="info-tip" role="tooltip"' in body
    assert "03.12.2026" in body
    assert "История заявок сохраняется" in body
    assert "15 мин" in body
    assert 'class="req-start-badge"' in body
    assert "с 03.12.2026" in body


def test_modern_month_picker_renders_on_department_page(ui_env):
    client, _s = ui_env
    _login(client, "admin@x.io")
    assert client.post("/d/akkaunting/months", data={"month": "2026-12", "start_date": "2026-12-01"},
                       follow_redirects=False).status_code == 303
    page = client.get("/d/akkaunting?month=2026-12").text
    assert 'class="pk-month-nav"' in page
    assert "data-range-picker" in page
    assert "data-fast-range" in page
    assert "Декабрь 2026" in page
    ws = client.get("/w/akkaunting?month=2026-12").text
    assert "data-range-picker" in ws
    assert "Декабрь 2026" in ws


def test_kanban_work_board_folded_when_empty(ui_env):
    client, _s = ui_env
    _login(client, "admin@x.io")
    assert client.post("/d/akkaunting/months", data={"month": "2026-12", "start_date": "2026-12-01"},
                       follow_redirects=False).status_code == 303

    # Empty: folded on both /d/akkaunting and /w/akkaunting, protected by data-keep-fold
    founder_empty = client.get("/d/akkaunting?month=2026-12").text
    assert '<details class="card vsec" id="work" data-keep-fold>' in founder_empty
    assert ":scope > details.card:not([data-keep-fold])" in founder_empty

    ws_empty = client.get("/w/akkaunting?month=2026-12").text
    assert '<details class="card vsec" id="work" data-keep-fold>' in ws_empty

    # With a task: unfolded on both /d/akkaunting and /w/akkaunting
    assert client.post(
        "/w/akkaunting/work",
        data={"title": "Проверить баланс", "detail": "Сверить по счетам"},
        follow_redirects=False,
    ).status_code == 303

    founder_with_task = client.get("/d/akkaunting?month=2026-12").text
    assert '<details class="card vsec" id="work" open data-keep-fold>' in founder_with_task

    ws_with_task = client.get("/w/akkaunting?month=2026-12").text
    assert '<details class="card vsec" id="work" open data-keep-fold>' in ws_with_task


def test_requests_custom_range_and_legacy_period_params(ui_env):
    client, _s = ui_env
    _login(client, "admin@x.io")

    custom = client.get("/requests?req_from=2026-12-14&req_to=2026-12-16").text
    assert "Замените прокси" in custom
    assert "Нужен бан" in custom
    recent_html = custom.split('id="recent-requests"', 1)[1]
    assert "Селфи по аккаунту" not in recent_html
    assert "14.12 — 16.12.2026" in custom
    assert 'name="req_from"' in custom and 'name="req_to"' in custom
    assert "Сегодня" in custom and "Эта неделя" in custom and "Этот месяц" in custom

    reversed_range = client.get("/requests?req_from=2026-12-16&req_to=2026-12-14").text
    assert "Замените прокси" in reversed_range
    assert "Нужен бан" in reversed_range

    day = client.get("/requests?req_period=day&req_date=2026-12-16").text
    assert "Замените прокси" in day
    assert "Нужен бан" not in day

    week = client.get("/requests?req_period=week&req_date=2026-12-16").text
    assert "Замените прокси" in week
    assert "Нужен бан" in week


def test_cross_month_range_keeps_kpi_on_start_month(ui_env):
    client, s = ui_env
    _login(client, "admin@x.io")
    assert client.post("/d/akkaunting/months", data={"month": "2026-11", "start_date": "2026-11-01"},
                       follow_redirects=False).status_code == 303
    assert client.post("/d/akkaunting/months", data={"month": "2026-12", "start_date": "2026-12-01"},
                       follow_redirects=False).status_code == 303

    page = client.get("/d/akkaunting?req_from=2026-11-20&req_to=2026-12-16").text
    assert "Аккаунтинг · 2026-11" in page
    assert "20.11 — 16.12.2026" in page
    assert "Замените прокси" in page
    assert "Селфи по аккаунту" in page
    assert "data-range-picker" in page


def test_requests_invite_link_grants_guest_access_without_account(ui_env):
    client, _s = ui_env
    secret = "test-requests-invite-secret"

    denied = client.get("/requests", follow_redirects=False)
    assert denied.status_code == 403
    assert "Заявки баинга" not in denied.text

    wrong = client.get("/requests?invite=wrong-secret", follow_redirects=False)
    assert wrong.status_code == 403
    assert "Нужна ссылка-приглашение" in wrong.text

    invited = client.get(
        f"/requests?invite={secret}&req_period=day&req_date=2026-12-16",
        follow_redirects=False,
    )
    assert invited.status_code == 303
    assert invited.headers["location"] == "/requests?req_period=day&req_date=2026-12-16"
    assert "kpi_requests_guest" in invited.cookies

    page = client.get("/requests?req_period=day&req_date=2026-12-16")
    assert page.status_code == 200
    assert "Заявки баинга" in page.text
    assert '<details class="card req-panel" id="buying-requests" open' in page.text
    assert "Замените прокси" in page.text
    assert "Выйти" not in page.text
    assert "Дашборд" not in page.text
    assert secret not in page.text
    assert "Ссылка без входа" not in page.text

    panel = client.get("/requests/panel?req_period=day&req_date=2026-12-16")
    assert panel.status_code == 200
    assert "Подробная статистика по заявкам" in panel.text

    dash = client.get("/dashboard", follow_redirects=False)
    assert dash.status_code == 303
    assert "/login" in dash.headers["location"]


def test_admin_does_not_see_legacy_requests_invite_banner(ui_env):
    client, _s = ui_env
    _login(client, "admin@x.io")
    body = client.get("/requests").text
    assert "Ссылка без входа" not in body
    assert "Публичная ссылка для просмотра (magic link)" in body


def test_requests_guest_access_disabled_without_secret(ui_env, monkeypatch):
    client, _s = ui_env
    monkeypatch.setattr(settings, "REQUESTS_INVITE_SECRET", "")
    unauth = client.get("/requests", follow_redirects=False)
    assert unauth.status_code == 303
    assert "/login" in unauth.headers["location"]


def _stub_analysis(monkeypatch, prompts):
    def fake_fetch(client, channel_id, thread_ts):
        parent = {"ts": thread_ts, "user": "UB1", "text": "parent"}
        reply = {"ts": f"{thread_ts}9", "user": "UW1", "text": f"ответ по треду {thread_ts}"}
        return [parent, reply]

    def fake_ask(prompt, model=None, timeout=None, **_kw):
        prompts.append(prompt)
        return (
            "Видна задержка первого ответа. "
            "slack://channel?team=T09T15BDACQ&id=C1&message=1"
        )

    monkeypatch.setattr(sr, "fetch_thread_replies", fake_fetch)
    monkeypatch.setattr("app.services.requests_analysis.ask", fake_ask)


def test_requests_analysis_visible_to_founder_and_invite_guest_only(ui_env):
    client, _s = ui_env
    _login(client, "founder@x.io")
    founder_page = client.get("/requests?req_from=2026-12-01&req_to=2026-12-16").text
    assert "Проанализировать заявки с помощью ИИ" in founder_page
    assert 'id="requests-analysis"' in founder_page

    client.cookies.clear()
    _login(client, "fin@x.io")
    employee_page = client.get("/requests?req_from=2026-12-01&req_to=2026-12-16", follow_redirects=False)
    assert employee_page.status_code == 403
    assert "Проанализировать заявки с помощью ИИ" not in employee_page.text
    assert 'id="requests-analysis"' not in employee_page.text
    denied = client.post("/requests/analyze", data={"req_from": "2026-12-01", "req_to": "2026-12-16"},
                         follow_redirects=False)
    assert denied.status_code == 403

    client.cookies.clear()
    _login(client, "viewer@x.io")
    viewer_page = client.get("/requests").text
    assert "Проанализировать заявки с помощью ИИ" not in viewer_page

    client.cookies.clear()
    invited = client.get("/requests?invite=test-requests-invite-secret", follow_redirects=True)
    assert invited.status_code == 200
    assert "Проанализировать заявки с помощью ИИ" in invited.text


def test_requests_analysis_runs_once_and_reuses_saved_result(ui_env, monkeypatch):
    client, s = ui_env
    prompts = []
    _stub_analysis(monkeypatch, prompts)
    _login(client, "founder@x.io")

    first = client.post(
        "/requests/analyze",
        data={"req_from": "2026-12-14", "req_to": "2026-12-16"},
        follow_redirects=False,
    )
    assert first.status_code == 200
    assert "<!doctype html>" not in first.text.lower()
    assert 'id="requests-analysis"' in first.text
    assert "Видна задержка первого ответа." in first.text
    assert "Обновить анализ" in first.text
    assert len(prompts) == 1
    assert "Замените прокси" in prompts[0]
    assert "Нужен бан" in prompts[0]
    assert "ответ по треду 1" in prompts[0]
    assert "Селфи по аккаунту" not in prompts[0]
    assert "все чатов" in prompts[0] or "всех чатов" in prompts[0]
    assert "slack://channel?team=T09T15BDACQ&id=C1&message=1" in prompts[0]
    assert "slack://channel?team=T09T15BDACQ&id=C2&message=2" in prompts[0]
    assert "Если упоминаешь конкретную заявку, поставь рядом её ссылку точно как в переписке." in prompts[0]
    assert 'href="slack://channel?team=T09T15BDACQ&amp;id=C1&amp;message=1"' in first.text
    assert ">Открыть</a>" in first.text

    second = client.get("/requests?req_from=2026-12-14&req_to=2026-12-16")
    assert "Видна задержка первого ответа." in second.text
    assert 'href="slack://channel?team=T09T15BDACQ&amp;id=C1&amp;message=1"' in second.text
    assert len(prompts) == 1

    other = client.get("/requests?req_from=2026-12-01&req_to=2026-12-16")
    assert "Видна задержка первого ответа." not in other.text
    assert "Проанализировать заявки с помощью ИИ" in other.text
    assert "Анализа за этот период ещё нет." in other.text

    from app.models import RequestAnalysis
    saved = s.query(RequestAnalysis).all()
    assert len(saved) == 1
    assert saved[0].date_from == "2026-12-14"
    assert saved[0].date_to == "2026-12-16"
    assert saved[0].request_count == 2

    client.cookies.clear()
    client.get("/requests?invite=test-requests-invite-secret", follow_redirects=True)
    guest = client.post(
        "/requests/analyze",
        data={"req_from": "2026-12-14", "req_to": "2026-12-16"},
        follow_redirects=False,
    )
    assert guest.status_code == 200
    assert "Видна задержка первого ответа." in guest.text
    assert len(prompts) == 1

    fragment = client.get("/requests/analysis?req_from=2026-12-14&req_to=2026-12-16")
    assert fragment.status_code == 200
    assert "Видна задержка первого ответа." in fragment.text

