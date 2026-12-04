"""Telegram delivery follows the same founder/employee split as in-app notifications."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base, get_db
from app.engine import generate_tasks, local_date, utcnow
from app.main import app
from app.models import Department, MonthRecord, User
from app.rules import load_template
from app.security import hash_password
from app.services.actions import open_month
from app.services.months import current_month, rules_of
from app.services import telegram


@pytest.fixture()
def db():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    maker = sessionmaker(bind=eng)
    s = maker()
    rules = load_template("finance_notion5")
    dept = Department(slug="finance", name="Финансы", kpi_holder="Даниил",
                      rules_json=rules.model_dump(mode="json"))
    s.add(dept)
    s.flush()
    s.add(User(email="f@x.io", password_hash=hash_password("pass-word-1"), role="founder", status="active",
               full_name="Фаундер", telegram_chat_id="111"))
    s.add(User(email="e@x.io", password_hash=hash_password("pass-word-1"), role="employee",
               status="active", department_id=dept.id, full_name="Даниил", telegram_chat_id="222"))
    s.commit()
    rec = open_month(s, dept, current_month(), f"{current_month()}-01", None)
    s.expire_all()
    yield s, dept, rec, maker
    s.close()
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture()
def client(db):
    _s, _dept, _rec, maker = db

    def override():
        ss = maker()
        try:
            yield ss
        finally:
            ss.close()

    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        yield c


def _login(c, email):
    assert c.post("/login", data={"email": email, "password": "pass-word-1"}, follow_redirects=False).status_code == 303


def _rev(db):
    s, dept, _rec, _maker = db
    s.expire_all()
    return s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept.id)).revision


def _capture(monkeypatch):
    sent = []

    def fake_post(method, payload, timeout=10):
        sent.append((method, payload))
        return {"ok": True, "result": {"username": "KpiTestBot"}}

    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(telegram, "_post", fake_post)
    monkeypatch.setattr(telegram, "_username", "KpiTestBot")
    return sent


def test_submit_reaches_founder_and_accept_reaches_employee(client, db, monkeypatch):
    sent = _capture(monkeypatch)
    s, _dept, rec, _maker = db
    month = current_month()
    rules = rules_of(rec)
    task = next(t for t in generate_tasks(month, rules, rec.start_date)
                if t.date == local_date(utcnow(), rules.timezone))

    _login(client, "e@x.io")
    assert client.post(f"/w/finance/{month}/submit", data={
        "task_id": task.id, "revision": str(_rev(db)), "comment": "готово",
    }, follow_redirects=False).status_code == 303

    founder_chats = [p["chat_id"] for m, p in sent if m == "sendMessage"]
    assert founder_chats == ["111"]
    assert "сдана задача" in sent[-1][1]["text"]

    sent.clear()
    _login(client, "f@x.io")
    assert client.post(f"/d/finance/{month}/review", data={
        "task_id": task.id, "decision": "accept", "comment": "ок", "revision": str(_rev(db)),
        **{f"check_{c.key}": "yes" for c in task.checks},
    }, follow_redirects=False).status_code == 303
    employee_chats = [p["chat_id"] for m, p in sent if m == "sendMessage"]
    assert employee_chats == ["222"]
    assert "Задача принята" in sent[-1][1]["text"]


def test_without_token_nothing_is_sent(client, db, monkeypatch):
    sent = []
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr(telegram, "_post", lambda *a, **k: sent.append(a))
    s, _dept, rec, _maker = db
    month = current_month()
    rules = rules_of(rec)
    task = next(t for t in generate_tasks(month, rules, rec.start_date)
                if t.date == local_date(utcnow(), rules.timezone))
    _login(client, "e@x.io")
    assert client.post(f"/w/finance/{month}/submit", data={
        "task_id": task.id, "revision": str(_rev(db)), "comment": "",
    }, follow_redirects=False).status_code == 303
    assert sent == []


def test_start_links_chat_and_stop_clears_it(db, monkeypatch):
    sent = _capture(monkeypatch)
    s, _dept, _rec, _maker = db
    employee = s.scalar(select(User).where(User.email == "e@x.io"))
    employee.telegram_link_code = "link-code"
    employee.telegram_chat_id = None
    s.commit()

    telegram.handle_update({"message": {"text": "/start link-code", "chat": {"id": 555}}}, db=s)
    s.expire_all()
    employee = s.scalar(select(User).where(User.email == "e@x.io"))
    assert employee.telegram_chat_id == "555"
    assert employee.telegram_link_code is None
    assert any("подключён" in p["text"] for _m, p in sent)

    telegram.handle_update({"message": {"text": "/stop", "chat": {"id": 555}}}, db=s)
    s.expire_all()
    employee = s.scalar(select(User).where(User.email == "e@x.io"))
    assert employee.telegram_chat_id is None


def test_notifications_page_offers_a_bot_link(client, db, monkeypatch):
    _capture(monkeypatch)
    s, _dept, _rec, _maker = db
    employee = s.scalar(select(User).where(User.email == "e@x.io"))
    employee.telegram_chat_id = None
    s.commit()
    _login(client, "e@x.io")
    assert "Бот не подключён" not in client.get("/notifications").text
    assert client.post("/notifications/telegram", follow_redirects=False).status_code == 303
    page = client.get("/notifications")
    assert page.status_code == 200
    assert "https://t.me/KpiTestBot?start=" in page.text
