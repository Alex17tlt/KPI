"""End-to-end smoke test: founder review workflow, today section, custom & strategic tasks."""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.engine import generate_tasks, iso, local_date, utcnow
from app.engine.calendar import at_local
from app.models import (AuditLog, CustomTask, Department, IssueRecord, MonthRecord, Notification, StrategicComment,
                       StrategicTask, TaskReview, TaskSubmission, User)
from app.rules import load_template
from app.security import hash_password
from app.services.actions import open_month
from app.services.attachments import UPLOAD_DIR, UPLOAD_PREFIX
from app.services.daily import today_view
from app.services.months import current_month, rules_of, safe_calc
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
    assert 'id="theme-toggle"' in client.get("/login").text
    _login(client, "f@x.io")

    # dashboard shows minimalistic overview without the big today section
    r = client.get("/dashboard")
    assert r.status_code == 200
    assert 'id="today"' not in r.text

    # dept view shows founder cards, today section, and no "Рабочее место" link
    r = client.get(f"/d/finance?month={month}")
    assert r.status_code == 200
    assert 'id="today"' in r.text and "Регулярные задачи сегодня" in r.text
    assert 'id="self-work"' in r.text
    assert 'id="strategic"' in r.text and 'id="custom"' not in r.text
    assert "Рабочее место" not in r.text
    assert 'id="theme-toggle"' in r.text
    assert 'class="founder-sidebar"' in r.text and 'class="vtiles"' not in r.text
    assert 'href="#tasks" data-tab="all"' in r.text
    assert 'href="#tab-tasks" data-tab="tasks" class="on" aria-current="location"' in r.text
    assert '<span class="sidebar-label">Стратегические задачи</span>' in r.text
    assert '<span class="sidebar-label">Обзор</span>' in r.text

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
        "title": "Автоматизация отчётности", "deadline": f"{month}-20", "detail": "Обновить интеграции",
        "kpi_impact": "on", "bonus_amount": "200", "penalty_amount": "0",
    }, follow_redirects=False)
    assert r.status_code == 303
    # Strategic and founder tasks still render in their own panes.
    page = client.get(f"/d/finance?month={month}").text
    assert 'class="vcard vitem"' in page and "Сверка с банком" in page and "Автоматизация отчётности" in page
    assert 'Просроченные задачи' not in page
    plus = '<span class="task-create-plus" aria-hidden="true">+</span>'
    assert f"<summary>{plus} Поставить задачу</summary>" in page
    assert page.index("Поставить задачу") < page.index('id="today"')
    tasks_pane = page.split('data-pane="tasks"', 1)[1].split('data-pane="strategic"', 1)[0]
    assert "Поставить задачу" in tasks_pane and 'class="card assign-top' in tasks_pane
    for pane in page.split('<section class="tab-pane" data-pane="')[1:]:
        assert "Поставить задачу" not in pane.split("</section>", 1)[0]
    assert page.count("assign-top") == 1
    assert f"<summary>{plus} Добавить стратегическую задачу</summary>" in page
    assert 'action="/d/finance/custom-tasks"' not in page
    assert "assign.hidden = name === 'strategic'" not in page
    assigned = client.post("/d/finance/work", data={
        "title": "Разовая проверка", "detail": "Без KPI", "deadline": f"{month}-06", "due_time": "18:00",
    }, follow_redirects=False)
    assert assigned.status_code == 303 and assigned.headers["location"].endswith("#work")
    s.expire_all()
    plain = s.scalar(select(CustomTask).where(CustomTask.title == "Разовая проверка"))
    assert plain is not None and plain.kpi_impact is False
    assert 'class="vdetail"' not in page
    assert '>Прислать реестр</textarea>' in page
    assert '>Обновить интеграции</textarea>' in page


def test_founder_sees_overdue_under_today(client, db, monkeypatch):
    s, dept, rec, maker = db
    rules = rules_of(rec)
    tasks = generate_tasks(rec.month, rules, rec.start_date)
    first = min(t.date for t in tasks)
    shown = first + timedelta(days=1)
    past_ids = {t.id for t in tasks if t.date < shown}

    now = at_local(shown, "12:00", rules.timezone)
    monkeypatch.setattr("app.routers.dashboard.utcnow", lambda: now)
    monkeypatch.setattr("app.routers.departments.utcnow", lambda: now)

    _login(client, "f@x.io")
    for title, due, time in (
        ("Вчерашний реестр", first, "12:00"),
        ("Утренний реестр", shown, "09:00"),
        ("Сегодняшний реестр", shown, "18:00"),
        ("Отправленный на проверку", first, "09:00"),
        ("Принятый реестр", first, "09:00"),
        ("Ожидается завтра", shown + timedelta(days=1), "12:00"),
    ):
        assert client.post("/d/finance/custom-tasks", data={
            "title": title, "due_date": due.isoformat(), "due_time": time,
        }, follow_redirects=False).status_code == 303
    s.expire_all()
    for title, status in (("Отправленный на проверку", "accepted"), ("Принятый реестр", "accepted")):
        task = s.scalar(select(CustomTask).where(CustomTask.title == title))
        task.status = status
        task.reviewed_at = iso(now - timedelta(days=1) if title == "Принятый реестр" else now)
        task.submitted_at = task.reviewed_at
    s.commit()

    calc, error = safe_calc(s, rec)
    assert error is None
    tv = today_view(s, dept, rec, calc, rules, now=now)
    assert {i["id"] for i in tv["items"] if i["kind"] == "task" and i["due"] < shown} == past_ids
    assert [(i["title"], i["status"]) for i in tv["items"] if i["kind"] == "custom"] == [
        ("Вчерашний реестр", "overdue"), ("Утренний реестр", "overdue"),
        ("Сегодняшний реестр", "pending"), ("Отправленный на проверку", "done"),
    ]

    page = client.get(f"/d/finance?month={rec.month}")
    assert page.status_code == 200
    queue = page.text.split('id="today"', 1)[1].split('</section>', 1)[0]
    assert "Регулярные задачи сегодня" in queue and "Просроченные задачи" not in queue
    assert 'id="overdue"' in queue and 'id="review-queue"' in queue
    assert "Отправленный на проверку" not in queue  # only overdue custom tasks join the regular queue
    assert "Утренний реестр" in queue and "Вчерашний реестр" in queue
    assert "Принятый реестр" not in queue and "Ожидается завтра" not in queue and "Сегодняшний реестр" not in queue
    board = page.text.split('id="self-work"', 1)[1].split('data-pane="strategic"', 1)[0]
    new = board.split('data-col="todo"', 1)[1].split('data-col="in_progress"', 1)[0]
    active = board.split('data-col="in_progress"', 1)[1].split('data-col="done"', 1)[0]
    done = board.split('data-col="done"', 1)[1]
    assert "Вчерашний реестр" in new and "Утренний реестр" in new and "Сегодняшний реестр" in new
    assert "Ожидается завтра" in new
    assert "Отправленный на проверку" in done and "Принять" not in board
    assert "Принятый реестр" in done

    dash_html = client.get("/dashboard").text
    assert 'id="today"' not in dash_html
    assert 'href="/d/finance#overdue"' in dash_html
    assert "Просрочено:" in dash_html
    assert "Динамика KPI" not in dash_html
    assert "потеряно на блоках" not in dash_html
    assert "Просрочено и не сдано задач" not in dash_html
    assert "блоков" not in dash_html
    assert "1 блок" not in dash_html


def test_calendar_shows_only_selected_day(client, db, monkeypatch):
    s, dept, rec, maker = db
    rules = rules_of(rec)
    tasks = generate_tasks(rec.month, rules, rec.start_date)
    due = tasks[0].date
    empty = due.replace(day=1)
    while any(t.date == empty for t in tasks):
        empty += timedelta(days=1)
    now = at_local(due, "10:00", rules.timezone)
    monkeypatch.setattr("app.routers.departments.utcnow", lambda: now)
    _login(client, "f@x.io")

    def calendar(day):
        response = client.get(f"/d/finance?month={rec.month}&day={day}")
        assert response.status_code == 200
        return response.context["task_calendar"]

    cal = calendar(due.isoformat())
    assert cal["selected"] == due
    assert all(r.task.date == due for r, _ in cal["items"])
    assert cal["items"]
    assert calendar("9999-01-01")["selected"] == due
    assert calendar("invalid")["selected"] == due
    assert not calendar(empty.isoformat())["items"]


def test_queue_review_controls_follow_role_and_month_closure(client, db):
    s, dept, rec, maker = db
    s.add(User(email="v@x.io", password_hash=hash_password("pass-word-1"), role="viewer", status="active"))
    s.add(CustomTask(department_id=dept.id, title="Реестр на проверке", due_date=f"{rec.month}-01",
                     status="accepted", submitted_at=iso(utcnow()), reviewed_at=iso(utcnow())))
    s.commit()

    _login(client, "v@x.io")
    url = f"/d/finance?month={rec.month}"
    response = client.get(url)
    assert response.status_code == 200
    assert "Реестр на проверке" in response.text and 'class="vreview"' not in response.text

    _login(client, "f@x.io")
    assert 'class="vreview"' in client.get(url).text
    rec.closure_json = {"at": iso(utcnow()), "by": "Founder", "note": "Закрыт"}
    s.commit()
    response = client.get(url)
    assert response.status_code == 200
    assert "Реестр на проверке" in response.text and 'class="vreview"' not in response.text


def test_issue_author_is_the_user_who_files_it(client, db):
    s, dept, rec, maker = db
    month = current_month()
    rules = rules_of(rec)
    _login(client, "f@x.io")
    page = client.get(f"/d/finance?month={month}")
    assert "Кто обнаружил" not in page.text
    assert 'name="found_by"' not in page.text
    assert 'name="category"' not in page.text and "Категория" not in page.text

    r = client.post(f"/d/finance/{month}/issue", data={
        "revision": str(_rev(db)),
        "date": f"{month}-01",
        "kind": next(iter(rules.penalties.kind_labels)),
        "severity": next(iter(rules.penalties.severity_amounts)),
        "description": "Расхождение",
        "found_by": "Чужое имя",
    }, follow_redirects=False)
    assert r.status_code == 303
    s.expire_all()
    item = s.scalar(select(IssueRecord))
    assert item.found_by == "f@x.io" and item.category == ""
    assert "Обнаружил: f@x.io" in client.get(f"/d/finance?month={month}").text


def test_employee_submit_and_founder_accept(client, db):
    s, dept, rec, maker = db
    month = current_month()
    rules = rules_of(rec)
    tasks = generate_tasks(month, rules, rec.start_date)
    t1 = next(t for t in tasks if t.date == local_date(utcnow(), rules.timezone))
    t2 = next(t for t in tasks if t.id != t1.id and t.date == local_date(utcnow(), rules.timezone))

    _login(client, "e@x.io")
    page = client.get("/w")
    assert page.status_code == 200
    assert 'id="self-work"' in page.text and 'id="strategic"' in page.text and 'id="issues"' in page.text
    assert 'class="vx"' in page.text and 'class="vtile' in page.text
    assert 'data-pane="custom"' not in page.text

    # submit two of today's tasks
    for t in (t1, t2):
        data = {"task_id": t.id, "revision": str(_rev(db)), "comment": ""}
        data.update({f"check_{c.key}": "yes" for c in t.checks})
        r = client.post(f"/w/finance/{month}/submit", data=data, follow_redirects=False)
        assert r.status_code == 303

    # founder sees them as awaiting review in the dept view today section, and quick badge on dashboard
    _login(client, "f@x.io")
    assert "На проверке:" in client.get("/dashboard").text
    r = client.get(f"/d/finance?month={month}")
    assert "На проверке" in r.text
    # a submitted task appears in exactly one lane (one review form)
    page = client.get(f"/d/finance?month={month}")
    assert page.status_code == 200
    for t in (t1, t2):
        assert page.text.count(f'name="task_id" value="{t.id}"') == 1
    assert 'id="review-queue"' in page.text
    assert 'placeholder="Комментарий (обязателен при возврате)"' in page.text
    assert 'formnovalidate>Принять</button>' in page.text
    response = client.get(f"/d/finance?month={month}&day={t1.date.isoformat()}&status=awaiting")
    shown = {r.task.id: status for r, status in response.context["task_calendar"]["items"]}
    assert shown[t1.id] == shown[t2.id] == "awaiting"

    # accept t1
    review_data = {
        "task_id": t1.id, "decision": "accept", "comment": "Спасибо", "revision": str(_rev(db)),
    }
    review_data.update({f"check_{c.key}": "yes" for c in t1.checks})
    r = client.post(f"/d/finance/{month}/review", data=review_data, follow_redirects=False)
    assert r.status_code == 303
    # Acceptance updates the daily card without changing calendar scoring status.
    response = client.get(f"/d/finance?month={month}&day={t1.date.isoformat()}")
    assert [item["status"] for item in response.context["today"]["items"] if item["id"] == t1.id] == ["done"]
    assert 'class="vcard vcard-done queue-item"' in response.text
    assert f'name="task_id" value="{t1.id}"' not in response.text
    assert any(r.task.id == t1.id and status in ("done", "violation")
               for r, status in response.context["task_calendar"]["items"])

    # returning a task without a comment is refused; the submission stays on review
    r = client.post(f"/d/finance/{month}/review", data={
        "task_id": t2.id, "decision": "decline", "comment": "   ", "revision": str(_rev(db)),
    }, follow_redirects=False)
    assert r.status_code == 303
    s.expire_all()
    refused = client.get(f"/d/finance?month={month}")
    assert "Комментарий: заполните поле." in refused.text
    assert f'name="task_id" value="{t2.id}"' in refused.text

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
    assert "На проверке:" in client.get("/dashboard").text
    assert "На проверке" in client.get(f"/d/finance?month={month}").text
    assert client.post(f"/w/finance/{month}/submit", data=data, follow_redirects=False).status_code == 403


def test_custom_task_review_flow(client, db):
    s, dept, rec, maker = db
    month = current_month()
    _login(client, "f@x.io")
    client.post("/d/finance/custom-tasks", data={
        "title": "Сверка с банком", "due_date": f"{month}-05", "due_time": "12:00",
        "kpi_impact": "on", "bonus_amount": "100", "penalty_amount": "0",
    }, follow_redirects=False)
    task = s.scalar(select(CustomTask))
    assert task.status == "todo" and task.kpi_impact

    _login(client, "e@x.io")
    r = client.post(f"/w/finance/custom/{task.id}/submit", data={"comment": "готово"},
                   follow_redirects=False)
    assert r.status_code == 303
    s.expire_all()
    submitted = s.get(CustomTask, task.id)
    assert submitted.status == "accepted" and not submitted.reviewed_by
    page = client.get("/w/finance").text
    board = page.split('id="self-work"', 1)[1]
    done = board.split('data-col="done"', 1)[1]
    assert "Сверка с банком" in done

    _login(client, "f@x.io")
    blank = client.post(f"/d/finance/custom-tasks/{task.id}/review",
                        data={"decision": "decline", "comment": "", "from": "work"},
                        follow_redirects=False)
    assert blank.status_code == 303
    s.expire_all()
    assert s.get(CustomTask, task.id).status == "accepted"
    assert "Комментарий: заполните поле." in client.get(blank.headers["location"]).text
    commented = client.post(f"/d/finance/custom-tasks/{task.id}/review",
                            data={"decision": "comment", "comment": "можно лучше", "from": "work"},
                            follow_redirects=False)
    assert commented.status_code == 303
    s.expire_all()
    kept = s.get(CustomTask, task.id)
    assert kept.status == "accepted" and kept.review_comment == "можно лучше"
    r = client.post(f"/d/finance/custom-tasks/{task.id}/review",
                   data={"decision": "decline", "comment": "не полный реестр", "from": "work"},
                   follow_redirects=False)
    assert r.status_code == 303
    s.expire_all()
    assert s.get(CustomTask, task.id).status == "in_progress"

    _login(client, "e@x.io")
    returned = client.get("/w/finance").text
    assert "не полный реестр" in returned
    active = returned.split('id="self-work"', 1)[1].split('data-col="in_progress"', 1)[1].split('data-col="done"', 1)[0]
    assert "Сверка с банком" in active
    client.post(f"/w/finance/custom/{task.id}/submit", data={"comment": ""}, follow_redirects=False)
    s.expire_all()
    assert s.get(CustomTask, task.id).status == "accepted"
    _login(client, "f@x.io")
    page = client.get(f"/d/finance?month={month}")
    assert 'data-status="accepted"' in page.text
    assert "Вернуть в работу" in page.text


def test_custom_task_start_and_auto_accept(client, db):
    s, dept, rec, maker = db
    month = current_month()
    _login(client, "f@x.io")
    client.post("/d/finance/custom-tasks", data={
        "title": "Без KPI", "due_date": f"{month}-05", "due_time": "12:00"}, follow_redirects=False)
    task = s.scalar(select(CustomTask))

    _login(client, "e@x.io")
    page = client.get("/w/finance").text
    assert f"/w/finance/custom/{task.id}/start" in page
    assert client.post(f"/w/finance/custom/{task.id}/start", follow_redirects=False).status_code == 303
    s.expire_all()
    assert s.get(CustomTask, task.id).status == "in_progress"
    # second start is rejected, status unchanged
    client.post(f"/w/finance/custom/{task.id}/start", follow_redirects=False)
    assert s.get(CustomTask, task.id).status == "in_progress"

    client.post(f"/w/finance/custom/{task.id}/submit", data={"comment": "ok"}, follow_redirects=False)
    s.expire_all()
    t = s.get(CustomTask, task.id)
    assert t.status == "accepted" and not t.reviewed_by and t.reviewed_at
    assert "Принято автоматически" in client.get("/w/finance").text

    # founder can return it; comment is required
    _login(client, "f@x.io")
    url = f"/d/finance/custom-tasks/{task.id}/review"
    client.post(url, data={"decision": "decline", "comment": ""}, follow_redirects=False)
    s.expire_all()
    assert s.get(CustomTask, task.id).status == "accepted"
    client.post(url, data={"decision": "decline", "comment": "переделать", "from": "assigned"}, follow_redirects=False)
    s.expire_all()
    assert s.get(CustomTask, task.id).status == "in_progress"
    # employee can resubmit the returned task
    _login(client, "e@x.io")
    assert "переделать" in client.get("/w/finance").text
    client.post(f"/w/finance/custom/{task.id}/submit", data={"comment": ""}, follow_redirects=False)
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


def test_finance_attachment_and_founder_radio_checks(client, db):
    s, dept, rec, maker = db
    month = current_month()
    rules = rules_of(rec)
    tasks = generate_tasks(month, rules, rec.start_date)
    task = next(t for t in tasks if t.date == local_date(utcnow(), rules.timezone))

    _login(client, "e@x.io")
    w_html = client.get("/w/finance").text
    # Employee view shows attachment fields and criteria header without self-scoring radios
    assert "Вложение к задаче" in w_html
    assert "Ссылка на Google Таблицу" in w_html
    assert "Ключевые пункты проверки фаундером" in w_html

    sheet_url = "https://docs.google.com/spreadsheets/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms/edit"
    # Employee submits task with optional Google Sheets spreadsheet link and comment, without radio answers
    r = client.post(f"/w/finance/{month}/submit", data={
        "task_id": task.id,
        "revision": str(_rev(db)),
        "comment": "Сверка выполнена, таблица приложена",
        "attachment_url": sheet_url,
    }, follow_redirects=False)
    assert r.status_code == 303

    # Employee workspace now shows awaiting status and attachment link
    emp_view = client.get("/w/finance").text
    assert sheet_url in emp_view
    assert "Google Таблица" in emp_view

    # Founder opens department page and reviews the task
    _login(client, "f@x.io")
    dept_html = client.get(f"/d/finance?month={month}").text
    assert "Сверка выполнена, таблица приложена" in dept_html
    assert sheet_url in dept_html
    # Founder hits radio buttons to confirm key points
    review_data = {
        "task_id": task.id,
        "decision": "accept",
        "comment": "Всё проверено, остатки сходятся",
        "revision": str(_rev(db)),
    }
    review_data.update({f"check_{c.key}": "yes" for c in task.checks})
    r = client.post(f"/d/finance/{month}/review", data=review_data, follow_redirects=False)
    assert r.status_code == 303

    # Check task is now accepted and has confirmed checks in DB
    s.expire_all()
    sub = s.scalar(select(TaskReview).where(TaskReview.task_id == task.id, TaskReview.action == "accepted"))
    assert sub is not None
    assert sub.comment == "Всё проверено, остатки сходятся"



def _attachment_card(html, task_id):
    return html.split(f'name="task_id" value="{task_id}"', 1)[1].split("</form>", 1)[0]


@pytest.fixture()
def attachment_calendar(db, monkeypatch):
    s, dept, _, _ = db
    # Friday → Monday is both a workweek and a month boundary.
    for month in ("2026-07", "2026-08"):
        if not s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept.id, MonthRecord.month == month)):
            open_month(s, dept, month, f"{month}-01", None)
    now = at_local(date(2026, 8, 3), "11:00", "Europe/Moscow")
    monkeypatch.setattr("app.routers.workspace.utcnow", lambda: now)
    return s, dept


def _attachment_post(client, s, dept, task_id, *, month=None, files=None, **fields):
    month = month or task_id.split(":")[1][:7]
    s.expire_all()
    rec = s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept.id, MonthRecord.month == month))
    payload = {"task_id": task_id, "revision": str(rec.revision), **fields}
    response = client.post(f"/w/{dept.slug}/{month}/submit", data=payload, files=files, follow_redirects=False)
    assert response.status_code == 303
    s.expire_all()
    return s.scalar(select(TaskSubmission).where(TaskSubmission.month_id == rec.id, TaskSubmission.task_id == task_id))


@pytest.mark.parametrize("keep_default", [True, False])
def test_attachment_carries_to_next_workday_and_can_be_cleared(client, attachment_calendar, keep_default):
    s, dept = attachment_calendar
    _login(client, "e@x.io")
    url = "https://docs.google.com/spreadsheets/d/example/edit"
    first = _attachment_post(client, s, dept, "daily:2026-07-31:morning", attachment_url=url)
    assert first and first.attachment_url == url
    choice = f'name="attachment_source_id" value="{first.id}"'
    page = client.get("/w/finance?month=2026-08").text
    monday = "daily:2026-08-03:morning"
    same = _attachment_card(page, monday)
    assert f"{choice} checked" in same and url in same
    assert "Охват: пятница и выходные." in page
    other = _attachment_card(page, "daily:2026-08-03:evening")
    assert choice in other and f"{choice} checked" not in other
    assert 'name="attachment_source_id" value="" checked' in other
    skipped = _attachment_card(page, "daily:2026-08-04:morning")
    assert choice not in skipped

    monday_sub = _attachment_post(client, s, dept, monday, attachment_source_id=str(first.id) if keep_default else "")
    assert monday_sub.attachment_url == (url if keep_default else None)
    assert monday_sub.attachment_name == ("Google Таблица" if keep_default else None)
    assert first.attachment_url == url
    tuesday = _attachment_card(client.get("/w/finance?month=2026-08").text, "daily:2026-08-04:morning")
    assert ('name="attachment_source_id"' in tuesday) is keep_default


def test_same_day_suggestion_can_be_used_but_declined_source_cannot(client, attachment_calendar):
    s, dept = attachment_calendar
    _login(client, "e@x.io")
    previous_id = "daily:2026-08-03:morning"
    previous = _attachment_post(client, s, dept, previous_id, attachment_url="https://example.test/register")
    source_id = previous.id
    evening = "daily:2026-08-03:evening"
    target = "daily:2026-08-04:morning"
    suggestion = _attachment_card(client.get("/w/finance?month=2026-08").text, evening)
    assert f'name="attachment_source_id" value="{source_id}">' in suggestion
    month = s.get(MonthRecord, previous.month_id)

    _login(client, "f@x.io")
    assert client.post("/d/finance/2026-08/review", data={
        "task_id": previous_id, "revision": str(month.revision), "decision": "decline",
        "comment": "переделать",
    }, follow_redirects=False).status_code == 303
    _login(client, "e@x.io")
    page = client.get("/w/finance?month=2026-08").text
    assert "example.test/register" not in _attachment_card(page, target)
    assert _attachment_post(client, s, dept, target, attachment_source_id=source_id) is None

    accepted_source = _attachment_post(client, s, dept, previous_id, attachment_url="https://example.test/revised")
    assert accepted_source is not None
    _login(client, "f@x.io")
    page = client.get("/d/finance?month=2026-08").text
    assert "https://example.test/revised" in page
    assert client.post("/d/finance/2026-08/review", data={
        "task_id": previous_id, "revision": str(month.revision), "decision": "accept",
    }, follow_redirects=False).status_code == 303
    _login(client, "e@x.io")
    other = _attachment_post(client, s, dept, evening, attachment_source_id=accepted_source.id)
    assert other.attachment_url == "https://example.test/revised"


def test_attachment_upload_can_replace_a_default_and_is_reused_by_reference(client, attachment_calendar, monkeypatch, tmp_path):
    monkeypatch.setattr("app.services.attachments.UPLOAD_ROOT", tmp_path)
    s, dept = attachment_calendar
    _login(client, "e@x.io")
    first = _attachment_post(client, s, dept, "daily:2026-07-31:morning", attachment_url="https://example.test/old")
    monday = _attachment_post(client, s, dept, "daily:2026-08-03:morning", attachment_source_id=first.id,
                              files={"attachment_file": ("Cash & payments.csv", b"amount,day\n10,1", "text/csv")})
    assert monday.attachment_name == "Cash & payments.csv"
    folder = tmp_path / dept.slug
    assert list(folder.iterdir())[0].read_bytes() == b"amount,day\n10,1"
    assert monday.attachment_url.startswith(f"/uploads/{dept.slug}/")
    tuesday = _attachment_post(client, s, dept, "daily:2026-08-04:morning", attachment_source_id=monday.id)
    assert (tuesday.attachment_url, tuesday.attachment_name) == (monday.attachment_url, monday.attachment_name)
    assert len(list(folder.iterdir())) == 1
    weds = _attachment_post(client, s, dept, "daily:2026-08-05:morning", attachment_source_id=tuesday.id,
                            attachment_url="https://example.test/new")
    assert weds.attachment_url == "https://example.test/new"


def test_ineligible_attachment_sources_do_not_save(client, attachment_calendar):
    s, dept = attachment_calendar
    employee = s.scalar(select(User).where(User.email == "e@x.io"))
    founder = s.scalar(select(User).where(User.email == "f@x.io"))
    august = s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept.id, MonthRecord.month == "2026-08"))
    other_dept = Department(slug="other", name="Other", rules_json=dept.rules_json)
    s.add(other_dept)
    s.flush()
    other_month = open_month(s, other_dept, "2026-08", "2026-08-01", None)
    foreign_sources = [
        TaskSubmission(month_id=august.id, task_id="daily:2026-08-03:morning", user_id=founder.id),
        TaskSubmission(month_id=other_month.id, task_id="daily:2026-08-03:morning", user_id=employee.id),
        TaskSubmission(month_id=august.id, task_id="daily:2026-08-04:evening", user_id=employee.id),
    ]
    for sub in foreign_sources:
        sub.at = iso(utcnow())
        sub.checks_json = {}
        sub.attachment_url = "https://example.test/not-eligible"
    s.add_all(foreign_sources)
    s.commit()
    _login(client, "e@x.io")
    target = "daily:2026-08-03:evening"
    page = client.get("/w/finance?month=2026-08").text
    assert "not-eligible" not in _attachment_card(page, target)
    for source_id in [sub.id for sub in foreign_sources] + [99999]:
        assert _attachment_post(client, s, dept, target, attachment_source_id=source_id) is None
        page = client.get("/w/finance?month=2026-08").text
        assert "Это вложение больше недоступно." in page
    assert _attachment_post(client, s, dept, target, attachment_url="/uploads/finance/0123456789_fake.csv") is None
    assert _attachment_post(client, s, dept, target, attachment_url="javascript:void(0)") is None
    assert august.revision == 0


def test_admin_clears_submitted_and_assigned_tasks(client, db):
    s, dept, rec, maker = db
    admin = User(email="a@x.io", password_hash=hash_password("pass-word-1"), role="admin", status="active")
    s.add(admin)
    s.flush()
    saved = UPLOAD_DIR / "0123456789_clear-me.txt"
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text("x", encoding="utf-8")
    try:
        s.add(TaskSubmission(month_id=rec.id, task_id="daily:2026-08-03:morning", at=iso(utcnow()), checks_json={},
                             attachment_url=UPLOAD_PREFIX + saved.name, user_id=admin.id))
        s.add(TaskReview(month_id=rec.id, task_id="daily:2026-08-03:morning", action="accepted", snapshot_json={}))
        s.add(CustomTask(department_id=dept.id, title="Назначенная", due_date=f"{rec.month}-01"))
        task = StrategicTask(department_id=dept.id, title="Стратегическая")
        s.add(task)
        s.flush()
        s.add(StrategicComment(task_id=task.id, body="ход"))
        s.add(IssueRecord(month_id=rec.id, department_id=dept.id, date=f"{rec.month}-01", kind="error",
                          severity="low", description="остаётся"))
        s.add(Notification(user_id=admin.id, kind="submit", title="Сдана задача"))
        s.add(Notification(user_id=admin.id, kind="signup", title="Новая заявка"))
        s.commit()

        _login(client, "e@x.io")
        denied = client.post("/admin/tasks/clear", follow_redirects=False)
        assert denied.status_code == 403

        _login(client, "a@x.io")
        page = client.get("/admin/users")
        assert page.status_code == 200 and 'action="/admin/tasks/clear"' in page.text
        cleared = client.post("/admin/tasks/clear", follow_redirects=True)
        assert cleared.status_code == 200
        assert "Сданных: 1, назначенных: 1, стратегических: 1" in cleared.text

        s.expire_all()
        assert s.scalar(select(TaskSubmission)) is None
        assert s.scalar(select(TaskReview)) is None
        assert s.scalar(select(CustomTask)) is None
        assert s.scalar(select(StrategicTask)) is None
        assert s.scalar(select(StrategicComment)) is None
        assert s.scalar(select(User).where(User.email == "e@x.io")) is not None
        assert s.scalar(select(IssueRecord)).description == "остаётся"
        assert s.scalar(select(Notification).where(Notification.kind == "submit")) is None
        assert s.scalar(select(Notification).where(Notification.kind == "signup")).title == "Новая заявка"
        assert s.scalar(select(AuditLog).where(AuditLog.action == "tasks_clear")) is not None
        assert not saved.exists()
    finally:
        saved.unlink(missing_ok=True)


def test_admin_deletes_custom_tasks_of_any_status(client, db):
    s, dept, rec, maker = db
    other = Department(slug="sales", name="Продажи", rules_json=load_template("finance_notion5").model_dump(mode="json"))
    s.add(other)
    s.flush()
    s.add(User(email="a@x.io", password_hash=hash_password("pass-word-1"), role="admin", status="active"))
    fresh = CustomTask(department_id=other.id, title="Новая тест", due_date=f"{rec.month}-02", status="todo")
    active = CustomTask(department_id=dept.id, title="В работе тест", due_date=f"{rec.month}-03", status="in_progress")
    done = CustomTask(department_id=dept.id, title="Сделанная тест", due_date=f"{rec.month}-04", status="accepted")
    s.add_all([fresh, active, done])
    s.commit()
    fresh_id, active_id, done_id = fresh.id, active.id, done.id

    _login(client, "f@x.io")
    assert client.post(f"/admin/custom-tasks/{done_id}/delete", follow_redirects=False).status_code == 403

    _login(client, "a@x.io")
    page = client.get("/admin/users").text
    assert "Новая тест" in page and "В работе тест" in page and "Сделанная тест" in page
    assert "Финансы" in page and "Продажи" in page
    assert f'action="/admin/custom-tasks/{done_id}/delete"' in page
    assert f"/d/finance/custom-tasks/{done_id}/delete" in client.get("/d/finance").text

    deleted = client.post(f"/admin/custom-tasks/{done_id}/delete", follow_redirects=True)
    assert deleted.status_code == 200 and "Задача удалена" in deleted.text and "Сделанная тест" not in deleted.text
    s.expire_all()
    assert s.get(CustomTask, done_id) is None
    client.post(f"/admin/custom-tasks/{fresh_id}/delete", follow_redirects=True)
    client.post(f"/admin/custom-tasks/{active_id}/delete", follow_redirects=True)
    s.expire_all()
    assert s.scalar(select(CustomTask)) is None


def test_admin_employee_view_keeps_assistant(client, db):
    s = db[0]
    s.add(User(email="a@x.io", password_hash=hash_password("pass-word-1"), role="admin", status="active"))
    s.commit()
    _login(client, "a@x.io")

    assert client.get("/w/finance").status_code == 200
    chat = client.get("/chat?dept=finance")
    assert chat.status_code == 200
    assert "Что мне нужно сдать на этой неделе?" in chat.text
    assert "Все отделы компании" not in chat.text
    assert "Лимит: 20 в час" in chat.text
    assert 'href="/w" class="on"' in chat.text
    assert 'href="/dashboard" class="on"' not in chat.text

    assert client.get("/dashboard").status_code == 200
    founder = client.get("/chat?dept=finance")
    assert "Все отделы компании" in founder.text
    assert "Кто отстаёт и почему?" in founder.text
    assert "Лимит: 20 в час" in founder.text

    client.cookies.clear()
    _login(client, "e@x.io")
    employee = client.get("/chat")
    assert employee.status_code == 200
    assert "Лимит: 10 в час" in employee.text
    assert "Лимит: 20 в час" not in employee.text
    assert 'href="/dashboard" class="on"' in founder.text
    assert 'href="/w" class="on"' not in founder.text


def test_chat_ajax_json_response(client, db, monkeypatch):
    from app.llm import chat as chat_module
    _login(client, "f@x.io")
    monkeypatch.setattr(chat_module, "call", lambda msgs, **kw: "Ответ ассистента: **всё в порядке**")

    # JSON POST
    res = client.post(
        "/chat",
        data={"question": "Как дела?", "dept": "finance"},
        headers={"Accept": "application/json"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["content"] == "Ответ ассистента: **всё в порядке**"
    assert data["html"] == "Ответ ассистента: <b>всё в порядке</b>"
    assert data["error"] is False

    # Empty question rejected
    bad = client.post(
        "/chat",
        data={"question": "   ", "dept": "finance"},
        headers={"Accept": "application/json"},
    )
    assert bad.status_code == 400
    assert bad.json()["ok"] is False


def test_chat_context_includes_custom_tasks(db):
    from app.llm.context import build_context
    s, dept, rec, maker = db
    ct = CustomTask(department_id=dept.id, title="Срочная сверка от фаундера", due_date=f"{rec.month}-15", status="todo")
    s.add(ct)
    s.commit()

    ctx_str = build_context(s, [dept])
    assert "Срочная сверка от фаундера" in ctx_str
    assert "custom_tasks" in ctx_str


def test_chat_conversation_history_new_and_delete(client, db, monkeypatch):
    from app.llm import chat as chat_module
    s, dept, rec, maker = db
    _login(client, "f@x.io")
    monkeypatch.setattr(chat_module, "call", lambda msgs, **kw: "Тестовый ответ")

    # Ask in first thread
    r1 = client.post("/chat", data={"question": "Первый вопрос фаундера", "dept": "finance"}, headers={"Accept": "application/json"})
    assert r1.status_code == 200
    t1 = r1.json()["thread"]

    # Start new thread
    r_new = client.post("/chat/new", data={"dept": "finance"}, follow_redirects=False)
    assert r_new.status_code == 303
    t2 = r_new.headers["location"].split("thread=")[1]
    assert t2 != t1

    # Ask in second thread
    r2 = client.post("/chat", data={"question": "Второй вопрос фаундера", "dept": "finance", "thread": t2}, headers={"Accept": "application/json"})
    assert r2.status_code == 200

    # Page should show both in sidebar
    page = client.get("/chat").text
    assert "Первый вопрос фаундера" in page
    assert "Второй вопрос фаундера" in page

    # Delete first thread
    del_res = client.post("/chat/delete", data={"thread": t1, "dept": "finance"}, follow_redirects=False)
    assert del_res.status_code == 303

    # First thread should be gone
    page2 = client.get("/chat").text
    assert "Первый вопрос фаундера" not in page2
    assert "Второй вопрос фаундера" in page2


def test_admin_users_page_renders_cards(client, db):
    s = db[0]
    s.add(User(email="a@x.io", password_hash=hash_password("pass-word-1"), role="admin", status="active"))
    s.commit()
    _login(client, "a@x.io")
    r = client.get("/admin/users")
    assert r.status_code == 200
    assert 'class="vcard vitem ucard' in r.text and 'name="full_name"' in r.text
    assert "<table" not in r.text.split('class="vx"')[1].split("Создать пользователя")[0]



def test_overdue_custom_task_marked_and_listed_for_employee(client, db):
    s, dept, rec, maker = db
    _login(client, "f@x.io")
    client.post("/d/finance/custom-tasks", data={"title": "Старая задача", "due_date": "2020-01-01", "due_time": "09:00"},
                follow_redirects=False)
    task = s.scalar(select(CustomTask).where(CustomTask.title == "Старая задача"))
    _login(client, "e@x.io")
    page = client.get("/w/finance")
    assert 'data-overdue="1"' in page.text and 'id="overdue"' in page.text
    overdue_block = page.text.split('id="overdue"', 1)[1].split('class="vprog"', 1)[0]
    assert "Старая задача" in overdue_block
    # once submitted it is accepted by default and no longer overdue
    client.post(f"/w/finance/custom/{task.id}/submit", data={"comment": ""}, follow_redirects=False)
    assert 'data-overdue="1"' not in client.get("/w/finance").text


def test_employee_sees_exact_violation_breakdown(client, db, monkeypatch):
    s, dept, rec, maker = db
    rules = rules_of(rec)
    tasks = generate_tasks(rec.month, rules, rec.start_date)
    morning = next(t for t in tasks if t.kind == "morning")
    evening = next(t for t in tasks if t.kind == "evening" and t.date == morning.date)
    now = evening.deadline + timedelta(hours=1)
    monkeypatch.setattr("app.services.months.utcnow", lambda: now)
    monkeypatch.setattr("app.routers.workspace.utcnow", lambda: now)

    # morning accepted with a failed cross-block check ("cards" -> block 4)
    checks_m = {c.key: (c.key != "cards") for c in morning.checks}
    s.add(TaskSubmission(month_id=rec.id, task_id=morning.id, at=iso(morning.deadline),
                         checks_json=checks_m, comment="", by_name="Даниил"))
    s.add(TaskReview(month_id=rec.id, task_id=morning.id, action="accepted", comment="ок", snapshot_json={}))
    # evening accepted late with all checks passing
    checks_e = {c.key: True for c in evening.checks}
    s.add(TaskSubmission(month_id=rec.id, task_id=evening.id, at=iso(evening.deadline + timedelta(minutes=20)),
                         checks_json=checks_e, comment="", by_name="Даниил"))
    s.add(TaskReview(month_id=rec.id, task_id=evening.id, action="accepted", comment="ок", snapshot_json={}))
    # add an alert issue (affects block 3) and a fined error issue
    s.add(IssueRecord(month_id=rec.id, department_id=dept.id, date=morning.date.isoformat(),
                      kind="alert", severity="minor", description="Пропущен алерт ДЗ"))
    s.add(IssueRecord(month_id=rec.id, department_id=dept.id, date=morning.date.isoformat(),
                      kind="error", severity="minor", description="Ошибка в сумме"))
    s.commit()

    _login(client, "e@x.io")
    page = client.get(f"/w/finance?month={rec.month}")
    assert page.status_code == 200
    html = page.text
    assert 'id="viol-details"' in html
    assert 'id="viol-block-1"' in html and 'id="viol-block-4"' in html and 'id="viol-block-3"' in html
    assert 'href="#viol-block-1"' in html and "Что нарушено ↓" in html
    assert morning.title in html and evening.title in html
    assert "из блока 1" in html
    assert "Списания разнесены; по непонятным задан вопрос" in html
    assert "Сдано после срока" in html
    assert "Пропущен алерт ДЗ" in html
    assert "Денежные штрафы по замечаниям:" in html
    assert 'href="#issues"' in html


def test_employee_sees_late_awaiting_violation_warning(client, db, monkeypatch):
    s, dept, rec, maker = db
    rules = rules_of(rec)
    tasks = generate_tasks(rec.month, rules, rec.start_date)
    task = next(t for t in tasks if t.zero_block_if_late)
    late_at = task.deadline + timedelta(minutes=30)
    monkeypatch.setattr("app.services.months.utcnow", lambda: late_at)
    monkeypatch.setattr("app.routers.workspace.utcnow", lambda: late_at)

    s.add(TaskSubmission(month_id=rec.id, task_id=task.id, at=iso(late_at),
                         checks_json={c.key: True for c in task.checks}, comment="сдал", by_name="Даниил"))
    s.commit()

    _login(client, "e@x.io")
    page = client.get(f"/w/finance?month={rec.month}")
    assert page.status_code == 200
    html = page.text
    assert "С опозданием" in html
    assert "обнуляет блок" in html
    assert f"блок {task.block} обнулён" in html
    assert 'href="#review"' in html
