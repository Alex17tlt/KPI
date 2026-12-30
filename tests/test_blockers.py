"""Tests for configurable daily-report blockers, override after deadline, approvals, and Slack reminders."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app.bootstrap import bootstrap
from app.db import Base
from app.engine import generate_tasks, local_date, parse_ts
from app.engine.calendar import at_local
from app.models import (AuditLog, Department, MonthRecord, Notification, ReportBlocker,
                        ReportBlockerApproval, ReportBlockerReminder, TaskSubmission, User)
from app.rules import build_rules, load_template
from app.security import hash_password
from app.services.actions import open_month
from app.services.blockers import send_due_blocker_reminders
from app.services.months import current_month, rules_of
from tests.test_smoke import _login, client, db  # noqa: F401


@pytest.fixture()
def setup_depts(db):
    """Create Analytics (target) + Finance (already in db, with month) + Accounting (no open month yet) + users."""
    s, finance, fin_rec, maker = db
    cur = current_month()

    # Analytics target dept with daily-report due at 14:00 MSK
    an_rules = load_template("analytics_daily").model_dump(mode="json")
    analitika = Department(slug="analitika", name="Аналитика", kpi_holder="Андрей", rules_json=an_rules)
    s.add(analitika)
    s.flush()
    an_rec = open_month(s, analitika, cur, f"{cur}-01", None)

    # Second blocking dept with no KPI month opened (fixed_salary)
    ops_rules = build_rules("fixed_salary", "Операции", 100000, "₽").model_dump(mode="json")
    ops = Department(slug="ops", name="Операции", kpi_holder="Иван", rules_json=ops_rules)
    s.add(ops)
    s.flush()

    s.add(User(email="admin@x.io", password_hash=hash_password("pass-word-1"), role="admin", status="active"))
    s.add(User(email="an@x.io", password_hash=hash_password("pass-word-1"), role="employee", status="active",
               department_id=analitika.id, full_name="Андрей"))
    s.add(User(email="ops@x.io", password_hash=hash_password("pass-word-1"), role="employee", status="active",
               department_id=ops.id, full_name="Иван"))
    s.add(User(email="v@x.io", password_hash=hash_password("pass-word-1"), role="viewer", status="active"))
    s.commit()
    return s, analitika, an_rec, finance, ops, cur


def _add_blocker(client, blocker_dept_id, *, text="Все данные проверены", time="13:00",
                 slack_enabled=False, slack_remind_minutes="30", slack_target="", enabled=True, task_key="daily-report"):
    data = {
        "task_key": task_key,
        "blocker_department_id": str(blocker_dept_id),
        "approval_text": text,
        "approval_time": time,
        "slack_remind_minutes": str(slack_remind_minutes),
        "slack_target": slack_target,
    }
    if enabled:
        data["enabled"] = "on"
    if slack_enabled:
        data["slack_enabled"] = "on"
    return client.post("/d/analitika/blockers", data=data, follow_redirects=False)


def _today_task(s, rec, now_utc):
    rules = rules_of(rec)
    today = local_date(now_utc, rules.timezone)
    return next(t for t in generate_tasks(rec.month, rules, rec.start_date) if t.date == today), today


# ── permissions & CRUD validation ────────────────────────────────────────────
def test_blocker_config_permissions_and_crud(client, setup_depts):
    s, analitika, an_rec, finance, ops, cur = setup_depts

    for email in ("an@x.io", "e@x.io", "v@x.io"):
        client.cookies.clear()
        _login(client, email)
        assert client.get("/d/analitika/blockers").status_code == 403
        assert _add_blocker(client, finance.id).status_code == 403

    # Founder can access and manage blockers
    client.cookies.clear()
    _login(client, "f@x.io")
    assert client.get("/d/analitika/blockers").status_code == 200
    assert 'href="/d/analitika/blockers"' in client.get("/d/analitika").text

    # Validation failures
    assert _add_blocker(client, analitika.id).status_code == 303  # self-block rejected via flash
    assert s.scalar(select(ReportBlocker)) is None
    assert _add_blocker(client, finance.id, time="25:99").status_code == 303
    assert s.scalar(select(ReportBlocker)) is None
    assert _add_blocker(client, finance.id, task_key="missing").status_code == 303
    assert s.scalar(select(ReportBlocker)) is None
    assert _add_blocker(client, finance.id, slack_remind_minutes="0").status_code == 303
    assert s.scalar(select(ReportBlocker)) is None
    assert _add_blocker(client, finance.id, slack_target="bad-id").status_code == 303
    assert s.scalar(select(ReportBlocker)) is None

    # Valid create by founder
    r = _add_blocker(client, finance.id, text="Финансы всё сверили", time="13:00",
                     slack_enabled=True, slack_remind_minutes="45", slack_target="C0123ABC")
    assert r.status_code == 303
    s.expire_all()
    b = s.scalar(select(ReportBlocker))
    assert b is not None
    assert (b.task_key, b.approval_time, b.slack_enabled, b.slack_remind_minutes, b.slack_target) == (
        "daily-report", "13:00", True, 45, "C0123ABC"
    )

    # Duplicate blocker dept for same task rejected
    _add_blocker(client, finance.id, text="Дубликат")
    s.expire_all()
    assert len(list(s.scalars(select(ReportBlocker)))) == 1

    # Admin can edit and see link in /admin/departments
    client.cookies.clear()
    _login(client, "admin@x.io")
    assert "/d/analitika/blockers" in client.get("/admin/departments").text
    client.post(f"/d/analitika/blockers/{b.id}", data={
        "task_key": "daily-report",
        "blocker_department_id": str(finance.id),
        "approval_text": "Обновлённый текст",
        "approval_time": "12:30",
        "enabled": "on",
        "slack_remind_minutes": "20",
        "slack_target": "U0999XYZ",
    }, follow_redirects=False)
    s.expire_all()
    b = s.get(ReportBlocker, b.id)
    assert b.approval_text == "Обновлённый текст" and b.approval_time == "12:30"
    assert b.slack_enabled is False and b.slack_remind_minutes == 20 and b.slack_target == "U0999XYZ"

    # Inline warning when approval_time >= report time (14:00)
    client.post(f"/d/analitika/blockers/{b.id}", data={
        "task_key": "daily-report",
        "blocker_department_id": str(finance.id),
        "approval_text": "Обновлённый текст",
        "approval_time": "14:00",
        "enabled": "on",
        "slack_remind_minutes": "20",
        "slack_target": "",
    }, follow_redirects=False)
    assert "Не раньше срока отчёта" in client.get("/d/analitika/blockers").text

    # Delete
    client.post(f"/d/analitika/blockers/{b.id}/delete", follow_redirects=False)
    s.expire_all()
    assert s.scalar(select(ReportBlocker)) is None


def _pin_now(monkeypatch, dt):
    for mod in (
        "app.engine.calculator.utcnow",
        "app.services.blockers.utcnow",
        "app.services.actions.utcnow",
        "app.services.months.utcnow",
        "app.routers.workspace.utcnow",
        "app.routers.departments.utcnow",
    ):
        monkeypatch.setattr(mod, lambda: dt)


# ── blocking, partial approval, full approval, lock after submit ─────────────
def test_two_blockers_gate_submission_and_lock_after_submit(client, setup_depts, monkeypatch):
    s, analitika, an_rec, finance, ops, cur = setup_depts
    # Pin "now" to 12:00 MSK (before 13:00 blocker deadline) on a valid date in current_month
    cur_date = local_date(datetime.now(timezone.utc), "Europe/Moscow")
    before_deadline = at_local(cur_date, "12:00", "Europe/Moscow")
    _pin_now(monkeypatch, before_deadline)

    _login(client, "f@x.io")
    _add_blocker(client, finance.id, text="Финансы подтвердили платежи", time="13:00")
    _add_blocker(client, ops.id, text="Операции подтвердили кабинеты", time="13:00")
    s.expire_all()
    b_fin = s.scalar(select(ReportBlocker).where(ReportBlocker.blocker_department_id == finance.id))
    b_ops = s.scalar(select(ReportBlocker).where(ReportBlocker.blocker_department_id == ops.id))
    task, today = _today_task(s, an_rec, before_deadline)

    # Employee of Analytics sees disabled form for TODAY and direct POST is rejected
    client.cookies.clear()
    _login(client, "an@x.io")
    ws = client.get(f"/w/analitika?month={cur}").text
    today_section = ws.split('id="today"', 1)[1].split('id="review"', 1)[0]
    assert "Сдача пока недоступна" in today_section
    assert "Финансы" in today_section and "Операции" in today_section
    assert 'name="blocker_override"' not in today_section
    assert '<button class="primary" type="submit" disabled>' in today_section

    resp = client.post(f"/w/analitika/{cur}/submit", data={
        "task_id": task.id, "revision": str(an_rec.revision),
    }, follow_redirects=True)
    assert "Сдача пока недоступна" in resp.text
    s.expire_all()
    assert s.scalar(select(TaskSubmission).where(TaskSubmission.task_id == task.id)) is None

    # Blocking dept 1 (Finance) approves
    client.cookies.clear()
    _login(client, "e@x.io")
    fin_ws = client.get(f"/w/finance?month={cur}").text
    assert "Финансы подтвердили платежи" in fin_ws
    client.post(f"/w/finance/blockers/{b_fin.id}/approve", data={
        "task_date": today.isoformat(), "approved": "1",
    }, follow_redirects=False)

    # Still blocked because Operations hasn't approved yet
    client.cookies.clear()
    _login(client, "an@x.io")
    s.expire_all()
    an_rec = s.get(MonthRecord, an_rec.id)
    resp = client.post(f"/w/analitika/{cur}/submit", data={
        "task_id": task.id, "revision": str(an_rec.revision),
    }, follow_redirects=True)
    assert "Операции" in resp.text and "Сдача пока недоступна" in resp.text

    # Unchecking works before submission
    client.cookies.clear()
    _login(client, "e@x.io")
    client.post(f"/w/finance/blockers/{b_fin.id}/approve", data={
        "task_date": today.isoformat(), "approved": "0",
    }, follow_redirects=False)
    s.expire_all()
    assert s.scalar(select(ReportBlockerApproval).where(ReportBlockerApproval.blocker_id == b_fin.id)) is None

    # Re-approve Finance
    client.post(f"/w/finance/blockers/{b_fin.id}/approve", data={
        "task_date": today.isoformat(), "approved": "1",
    }, follow_redirects=False)

    # Blocking dept 2 (Operations — NO open KPI month!) still sees approval card and approves
    client.cookies.clear()
    _login(client, "ops@x.io")
    ops_ws = client.get(f"/w/ops?month={cur}").text
    assert "Операции подтвердили кабинеты" in ops_ws
    assert "Подтверждения для других отделов" in ops_ws
    client.post(f"/w/ops/blockers/{b_ops.id}/approve", data={
        "task_date": today.isoformat(), "approved": "1",
    }, follow_redirects=False)

    # Now Analytics can submit TODAY's report normally (no override checkbox needed); tomorrow remains gated
    client.cookies.clear()
    _login(client, "an@x.io")
    ws_ready = client.get(f"/w/analitika?month={cur}").text
    today_ready = ws_ready.split('id="today"', 1)[1].split('id="review"', 1)[0]
    assert "Сдача пока недоступна" not in today_ready
    assert 'name="blocker_override"' not in today_ready
    s.expire_all()
    an_rec = s.get(MonthRecord, an_rec.id)
    client.post(f"/w/analitika/{cur}/submit", data={
        "task_id": task.id, "revision": str(an_rec.revision),
    }, follow_redirects=False)
    s.expire_all()
    sub = s.scalar(select(TaskSubmission).where(TaskSubmission.task_id == task.id))
    assert sub is not None and sub.blocker_override is False

    # Approval is locked after report submission
    client.cookies.clear()
    _login(client, "ops@x.io")
    locked_resp = client.post(f"/w/ops/blockers/{b_ops.id}/approve", data={
        "task_date": today.isoformat(), "approved": "0",
    }, follow_redirects=True)
    assert "уже сдан" in locked_resp.text
    s.expire_all()
    assert s.scalar(select(ReportBlockerApproval).where(
        ReportBlockerApproval.blocker_id == b_ops.id,
        ReportBlockerApproval.task_date == today.isoformat(),
    )) is not None


# ── override after blocker deadline ──────────────────────────────────────────
def test_override_unlocks_only_after_deadline_and_requires_checkbox(client, setup_depts, monkeypatch):
    s, analitika, an_rec, finance, ops, cur = setup_depts
    cur_date = local_date(datetime.now(timezone.utc), "Europe/Moscow")
    after_first = at_local(cur_date, "13:10", "Europe/Moscow")
    after_both = at_local(cur_date, "13:35", "Europe/Moscow")

    _login(client, "f@x.io")
    _add_blocker(client, finance.id, text="Финансы ок", time="13:00")
    _add_blocker(client, ops.id, text="Операции ок", time="13:30")
    task, _ = _today_task(s, an_rec, after_first)

    # At 13:10, Finance deadline passed but Operations (13:30) has NOT -> TODAY is still blocked!
    _pin_now(monkeypatch, after_first)
    client.cookies.clear()
    _login(client, "an@x.io")
    ws_mid = client.get(f"/w/analitika?month={cur}").text
    today_mid = ws_mid.split('id="today"', 1)[1].split('id="review"', 1)[0]
    assert "Сдача пока недоступна" in today_mid
    assert 'name="blocker_override"' not in today_mid

    # At 13:35, BOTH unapproved blocker deadlines have passed -> override checkbox unlocked
    _pin_now(monkeypatch, after_both)

    ws_ov = client.get(f"/w/analitika?month={cur}").text
    assert 'name="blocker_override"' in ws_ov
    assert "Финансы" in ws_ov and "Операции" in ws_ov

    # POST without override checkbox is rejected
    s.expire_all()
    an_rec = s.get(MonthRecord, an_rec.id)
    bad = client.post(f"/w/analitika/{cur}/submit", data={
        "task_id": task.id, "revision": str(an_rec.revision),
    }, follow_redirects=True)
    assert "самостоятельной сдачи" in bad.text
    s.expire_all()
    assert s.scalar(select(TaskSubmission).where(TaskSubmission.task_id == task.id)) is None

    # POST with override checkbox succeeds and records override + audit + founder notification
    s.expire_all()
    an_rec = s.get(MonthRecord, an_rec.id)
    ok = client.post(f"/w/analitika/{cur}/submit", data={
        "task_id": task.id, "revision": str(an_rec.revision), "blocker_override": "on",
    }, follow_redirects=False)
    assert ok.status_code == 303
    s.expire_all()
    sub = s.scalar(select(TaskSubmission).where(TaskSubmission.task_id == task.id))
    assert sub is not None and sub.blocker_override is True
    assert "Финансы" in sub.blocker_override_note and "Операции" in sub.blocker_override_note

    notif = s.scalar(select(Notification).where(Notification.kind == "submit"))
    assert notif is not None and "без подтверждения" in notif.body
    audit = s.scalar(select(AuditLog).where(AuditLog.action == "submit"))
    assert audit is not None and audit.details.get("blocker_override") is True

    # Founder sees override warning on review card
    client.cookies.clear()
    _login(client, "f@x.io")
    founder_page = client.get(f"/d/analitika?month={cur}").text
    assert "Сдано самостоятельно без подтверждения" in founder_page
    assert "Финансы" in founder_page and "Операции" in founder_page


# ── Slack reminders ──────────────────────────────────────────────────────────
class _FakeSlackClient:
    def __init__(self, email_map=None):
        self.email_map = email_map or {}
        self.opened = []
        self.posted = []

    def users_lookupByEmail(self, email):
        if email not in self.email_map:
            raise RuntimeError("users_not_found")
        return {"user": {"id": self.email_map[email]}}

    def conversations_open(self, users):
        self.opened.append(list(users))
        return {"channel": {"id": f"D_{users[0]}"}}

    def chat_postMessage(self, channel, text):
        self.posted.append((channel, text))
        return {"ok": True}


def test_slack_reminder_timing_idempotency_and_targets(setup_depts):
    s, analitika, an_rec, finance, ops, cur = setup_depts
    cur_date = local_date(datetime.now(timezone.utc), "Europe/Moscow")

    b_chan = ReportBlocker(
        target_department_id=analitika.id, task_key="daily-report",
        blocker_department_id=finance.id, approval_text="Проверьте платежи",
        approval_time="13:00", enabled=True, slack_enabled=True,
        slack_remind_minutes=30, slack_target="C01CHAN",
    )
    b_email = ReportBlocker(
        target_department_id=analitika.id, task_key="daily-report",
        blocker_department_id=ops.id, approval_text="Проверьте кабинеты",
        approval_time="13:00", enabled=True, slack_enabled=True,
        slack_remind_minutes=30, slack_target="",
    )
    s.add_all([b_chan, b_email])
    s.commit()

    fake = _FakeSlackClient(email_map={"ops@x.io": "U0OPS1"})

    # Outside window (12:00, reminder starts at 12:30) -> nothing sent
    assert send_due_blocker_reminders(s, client=fake, now=at_local(cur_date, "12:00", "Europe/Moscow")) == 0
    assert fake.posted == []

    # Past deadline (13:05) -> nothing sent
    assert send_due_blocker_reminders(s, client=fake, now=at_local(cur_date, "13:05", "Europe/Moscow")) == 0
    assert fake.posted == []

    # Inside window (12:35) -> sends once to channel and once via email lookup DM
    assert send_due_blocker_reminders(s, client=fake, now=at_local(cur_date, "12:35", "Europe/Moscow")) == 2
    channels = {ch for ch, _ in fake.posted}
    assert channels == {"C01CHAN", "D_U0OPS1"}
    assert any("Проверьте платежи" in txt for ch, txt in fake.posted if ch == "C01CHAN")
    assert any("Проверьте кабинеты" in txt for ch, txt in fake.posted if ch == "D_U0OPS1")

    # Second tick inside same window -> idempotent, nothing re-sent
    assert send_due_blocker_reminders(s, client=fake, now=at_local(cur_date, "12:45", "Europe/Moscow")) == 0
    assert len(fake.posted) == 2

    # Ledger recorded for today
    assert len(list(s.scalars(select(ReportBlockerReminder)))) == 2


def test_slack_reminder_skips_when_disabled_or_already_approved(setup_depts):
    s, analitika, an_rec, finance, ops, cur = setup_depts
    cur_date = local_date(datetime.now(timezone.utc), "Europe/Moscow")

    b_off = ReportBlocker(
        target_department_id=analitika.id, task_key="daily-report",
        blocker_department_id=finance.id, approval_text="Off",
        approval_time="13:00", enabled=True, slack_enabled=False,
        slack_remind_minutes=30, slack_target="C01OFF",
    )
    b_done = ReportBlocker(
        target_department_id=analitika.id, task_key="daily-report",
        blocker_department_id=ops.id, approval_text="Already done",
        approval_time="13:00", enabled=True, slack_enabled=True,
        slack_remind_minutes=30, slack_target="C01DONE",
    )
    s.add_all([b_off, b_done])
    s.flush()
    s.add(ReportBlockerApproval(blocker_id=b_done.id, task_date=cur_date.isoformat(), approved_by_name="Иван"))
    s.commit()

    fake = _FakeSlackClient()
    assert send_due_blocker_reminders(s, client=fake, now=at_local(cur_date, "12:40", "Europe/Moscow")) == 0
    assert fake.posted == []


# ── bootstrap migration ──────────────────────────────────────────────────────
def test_bootstrap_adds_blocker_override_columns_to_legacy_task_submissions():
    eng = create_engine("sqlite://")
    with eng.begin() as conn:
        conn.execute(text("""
            CREATE TABLE task_submissions (
                id INTEGER PRIMARY KEY,
                month_id INTEGER,
                task_id VARCHAR(200),
                at VARCHAR(30),
                checks_json JSON,
                comment TEXT DEFAULT '',
                user_id INTEGER,
                by_name VARCHAR(200) DEFAULT ''
            )
        """))
    Base.metadata.create_all(eng)
    Session = sessionmaker(bind=eng)
    with Session() as s:
        bootstrap(s)
        bootstrap(s)  # idempotent
        cols = {row[1] for row in s.execute(text("PRAGMA table_info(task_submissions)"))}
        assert "blocker_override" in cols
        assert "blocker_override_note" in cols
        tables = {row[0] for row in s.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}
        assert {"report_blockers", "report_blocker_approvals", "report_blocker_reminders"} <= tables
