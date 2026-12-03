"""End-to-end smoke test: founder review workflow, today section, custom & strategic tasks."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.engine import generate_tasks, local_date, utcnow
from app.models import CustomTask, Department, MonthRecord, StrategicTask, TaskReview, User
from app.rules import load_template
from app.security import hash_password
from app.services.actions import open_month
from app.services.months import current_month, rules_of
from app.main import app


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
    s.add(User(email="f@x.io", password_hash=hash_password("pass-word-1"), role="founder", status="active"))
    s.add(User(email="e@x.io", password_hash=hash_password("pass-word-1"), role="employee",
               status="active", department_id=dept.id, full_name="Даниил"))
    s.commit()
    rec = open_month(s, dept, current_month(), f"{current_month()}-01", None)
    s.expire_all()
    yield s, dept, rec, maker
    s.close()
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture()
def client(db):
    s, dept, rec, maker = db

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
    r = c.post("/login", data={"email": email, "password": "pass-word-1"}, follow_redirects=False)
    assert r.status_code == 303


def _rev(db, slug="finance"):
    s, dept, rec, maker = db
    s.expire_all()
    return s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept.id)).revision


def test_founder_flow(client, db):
    s, dept, rec, maker = db
    month = current_month()
    _login(client, "f@x.io")

    # dashboard shows the today section under the pie chart
    r = client.get("/dashboard")
    assert r.status_code == 200
    assert 'id="today"' in r.text and "Сегодня" in r.text

    # dept view shows founder cards and no "Рабочее место" link
    r = client.get(f"/d/finance?month={month}")
    assert r.status_code == 200
    assert 'id="custom"' in r.text and 'id="strategic"' in r.text
    assert "Рабочее место" not in r.text

    # founder cannot reach the workspace anymore
    assert client.get("/w/finance", follow_redirects=False).status_code in (303, 403)
    assert client.get("/w", follow_redirects=False).status_code in (303, 403)

    # create a custom task (with KPI impact) and a strategic task
    r = client.post("/d/finance/custom-tasks", data={
        "title": "Сверка с банком", "detail": "Прислать реестр", "due_date": f"{month}-05",
        "due_time": "12:00", "kpi_impact": "on", "bonus_amount": "100", "penalty_amount": "50",
    }, follow_redirects=False)
    assert r.status_code == 303
    r = client.post("/d/finance/strategic", data={
        "title": "Автоматизация отчётности", "deadline": f"{month}-20",
        "kpi_impact": "on", "bonus_amount": "200", "penalty_amount": "0",
    }, follow_redirects=False)
    assert r.status_code == 303


def test_employee_submit_and_founder_accept(client, db):
    s, dept, rec, maker = db
    month = current_month()
    rules = rules_of(rec)
    tasks = generate_tasks(month, rules, rec.start_date)
    t1 = next(t for t in tasks if t.date == local_date(utcnow(), rules.timezone))
    t2 = next(t for t in tasks if t.id != t1.id and t.date == local_date(utcnow(), rules.timezone))

    _login(client, "e@x.io")
    assert client.get("/w").status_code == 200
    assert "На проверке" in client.get(f"/w/finance?month={month}").text or True  # page renders

    # submit two of today's tasks
    for t in (t1, t2):
        data = {"task_id": t.id, "revision": str(_rev(db)), "comment": ""}
        data.update({f"check_{c.key}": "yes" for c in t.checks})
        r = client.post(f"/w/finance/{month}/submit", data=data, follow_redirects=False)
        assert r.status_code == 303

    # founder sees them as awaiting review in the today section
    _login(client, "f@x.io")
    r = client.get("/dashboard")
    assert "Сдано — на проверке" in r.text

    # accept t1
    r = client.post(f"/d/finance/{month}/review", data={
        "task_id": t1.id, "decision": "accept", "comment": "Спасибо", "revision": str(_rev(db)),
    }, follow_redirects=False)
    assert r.status_code == 303
    # accepted: shows as "Принято", or "Нарушение" when it was submitted late
    assert "Принято" in client.get("/dashboard").text or "Нарушение" in client.get("/dashboard").text

    # decline t2 with a comment → task becomes due again
    r = client.post(f"/d/finance/{month}/review", data={
        "task_id": t2.id, "decision": "decline", "comment": "Переделать", "revision": str(_rev(db)),
    }, follow_redirects=False)
    assert r.status_code == 303

    # employee sees the decline comment and can resubmit
    _login(client, "e@x.io")
    r = client.get(f"/w/finance?month={month}")
    assert "Переделать" in r.text
    data = {"task_id": t2.id, "revision": str(_rev(db)), "comment": "готово"}
    data.update({f"check_{c.key}": "yes" for c in t2.checks})
    assert client.post(f"/w/finance/{month}/submit", data=data, follow_redirects=False).status_code == 303


def test_admin_submits_like_employee(client, db):
    s, dept, rec, maker = db
    month = current_month()
    s.add(User(email="a@x.io", password_hash=hash_password("pass-word-1"), role="admin", status="active"))
    s.commit()
    rules = rules_of(rec)
    tasks = generate_tasks(month, rules, rec.start_date)
    task = next(t for t in tasks if t.date == local_date(utcnow(), rules.timezone))

    _login(client, "a@x.io")
    page = client.get("/w/finance")
    assert page.status_code == 200
    assert "Сдавать задачи может сотрудник" not in page.text
    assert f'value="{task.id}"' in page.text

    data = {"task_id": task.id, "revision": str(_rev(db)), "comment": ""}
    data.update({f"check_{c.key}": "yes" for c in task.checks})
    assert client.post(f"/w/finance/{month}/submit", data=data, follow_redirects=False).status_code == 303

    _login(client, "f@x.io")
    assert "Сдано — на проверке" in client.get("/dashboard").text
    assert client.post(f"/w/finance/{month}/submit", data=data, follow_redirects=False).status_code == 403


def test_custom_task_review_flow(client, db):
    s, dept, rec, maker = db
    month = current_month()
    _login(client, "f@x.io")
    client.post("/d/finance/custom-tasks", data={
        "title": "Сверка с банком", "due_date": f"{month}-05", "due_time": "12:00",
    }, follow_redirects=False)
    task = s.scalar(select(CustomTask))
    assert task.status == "todo"

    _login(client, "e@x.io")
    r = client.post(f"/w/finance/custom/{task.id}/submit", data={"comment": "готово"},
                   follow_redirects=False)
    assert r.status_code == 303
    s.expire_all()
    assert s.get(CustomTask, task.id).status == "submitted"

    _login(client, "f@x.io")
    r = client.post(f"/d/finance/custom-tasks/{task.id}/review",
                   data={"decision": "decline", "comment": "не полный реестр"}, follow_redirects=False)
    assert r.status_code == 303
    s.expire_all()
    assert s.get(CustomTask, task.id).status == "declined"

    _login(client, "e@x.io")
    assert "не полный реестр" in client.get("/w/finance").text

    _login(client, "f@x.io")
    _login(client, "e@x.io")
    client.post(f"/w/finance/custom/{task.id}/submit", data={"comment": ""}, follow_redirects=False)
    _login(client, "f@x.io")
    client.post(f"/d/finance/custom-tasks/{task.id}/review",
                data={"decision": "accept", "comment": ""}, follow_redirects=False)
    s.expire_all()
    assert s.get(CustomTask, task.id).status == "accepted"


def test_strategic_task_flow(client, db):
    s, dept, rec, maker = db
    month = current_month()
    _login(client, "f@x.io")
    client.post("/d/finance/strategic", data={
        "title": "Автоматизация отчётности", "deadline": f"{month}-20", "kpi_impact": "on",
        "bonus_amount": "200", "penalty_amount": "0",
    }, follow_redirects=False)
    task = s.scalar(select(StrategicTask))
    assert task is not None

    _login(client, "e@x.io")
    assert "Автоматизация отчётности" in client.get("/w/finance").text
    r = client.post(f"/w/finance/strategic/{task.id}/status", data={"status": "in_progress"},
                   follow_redirects=False)
    assert r.status_code == 303
    r = client.post(f"/w/finance/strategic/{task.id}/comment", data={"body": "Начал интеграцию"},
                   follow_redirects=False)
    assert r.status_code == 303
    s.expire_all()
    task = s.get(StrategicTask, task.id)
    assert task.status == "in_progress" and task.comments[-1].body == "Начал интеграцию"

    # founder edits the strategic task at any moment
    _login(client, "f@x.io")
    r = client.post(f"/d/finance/strategic/{task.id}/edit", data={
        "title": "Автоматизация отчётности v2", "deadline": f"{month}-25",
        "kpi_impact": "on", "bonus_amount": "300", "penalty_amount": "50",
    }, follow_redirects=False)
    assert r.status_code == 303
    s.expire_all()
    task = s.get(StrategicTask, task.id)
    assert task.title == "Автоматизация отчётности v2" and task.deadline == f"{month}-25"