"""Percent-of-metric / fixed-salary departments, the extended rules editor, and the admin departments UI."""
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.engine import Closure, MetricValue, MonthState, Rules, calculate_month, parse_ts
from app.bootstrap import bootstrap
from app.models import AuditLog, CustomTask, Department, MonthRecord, RuleVersion, User, WorkItem
from app.rules import build_rules, load_template
from app.security import hash_password
from app.services.months import current_month
from app.services.rules_edit import EditError, apply_edits, diff_rules, parse_edits
from tests.test_smoke import _login, client, db  # noqa: F401  (fixtures)

END = parse_ts("2026-12-03T12:00:00.000Z")
SRC = "Отчёт трекера за ноябрь"


def acct(spend=300000, expenses=None, fulfilment=None, closed=True, evidence=SRC, **tweak) -> MonthState:
    rules = load_template("accounting_olesya")
    if tweak:
        data = rules.model_dump(mode="json")
        data.update(tweak)
        rules = Rules.model_validate(data)
    metrics = {}
    if spend is not None:
        metrics["spend"] = MetricValue(spend, evidence)
    if expenses is not None:
        metrics["expenses"] = MetricValue(expenses, "")
    if fulfilment is not None:
        metrics["fulfilment_percent"] = MetricValue(fulfilment, "")
    st = MonthState(month="2026-11", rules=rules, start_date="2026-11-01", metrics=metrics)
    if closed:
        st.closure = Closure(END, "HR", "Проверено")
    return st


# ── engine: percent-of-metric bonus ──────────────────────────────────────────
def test_bonus_is_quarter_percent_of_spend_and_uncapped():
    r = calculate_month(acct(300000), END)
    assert r.bonus == pytest.approx(750) and r.variable_bonus and not r.provisional
    assert r.max_bonus == 0 and r.needs_tasks is False and r.total_tasks == 0
    assert calculate_month(acct(10_000_000), END).bonus == pytest.approx(25000)  # no cap


def test_salary_in_another_currency_is_not_added_to_bonus():
    r = calculate_month(acct(300000), END)
    assert r.total == pytest.approx(750)                       # bonus only; the ruble salary is shown separately
    same = calculate_month(acct(300000, fixed_currency=""), END)
    assert same.total == pytest.approx(80000 + 750)


def test_spend_needs_evidence_before_bonus_is_earned():
    r = calculate_month(acct(300000, evidence=""), END)
    assert r.missing_metrics == ["spend"] and r.bonus == 0 and r.provisional
    assert r.potential_bonus == pytest.approx(750)             # forecast still shown
    assert calculate_month(acct(None), END).missing_metrics == ["spend"]


def test_open_month_is_provisional_forecast():
    r = calculate_month(acct(120000, closed=False), parse_ts("2026-11-15T12:00:00.000Z"))
    assert r.provisional and r.bonus == 0 and r.potential_bonus == pytest.approx(300)


# ── engine: tracked-only and derived metrics ─────────────────────────────────
def _with_derived_cost(st: MonthState) -> MonthState:
    data = st.rules.model_dump(mode="json")
    data["metrics"].append({
        "key": "expenses", "label": "Расходы", "unit": "$", "min_value": 0, "max_value": 100000000,
        "require_evidence": False,
    })
    data["metrics"].append({
        "key": "cost_percent", "label": "Кост", "unit": "%", "min_value": 0, "max_value": 100,
        "direction": "lower", "ratio": {"numerator": "expenses", "denominator": "spend", "multiplier": 100},
    })
    st.rules = Rules.model_validate(data)
    return st


def test_derived_ratio_is_blank_when_the_denominator_is_zero():
    r = calculate_month(_with_derived_cost(acct(300000, expenses=15000)), END)
    assert r.metric_values["cost_percent"] == pytest.approx(5.0)
    zero = calculate_month(_with_derived_cost(acct(0, expenses=500)), END)
    assert zero.metric_values["cost_percent"] is None and zero.bonus == 0
    assert zero.metric_values["expenses"] == 500
    assert "cost_percent" not in calculate_month(acct(300000), END).metric_values


def test_tracked_metrics_do_not_change_bonus_or_block_closing():
    base = calculate_month(acct(300000), END)
    other = calculate_month(acct(300000, expenses=900000, fulfilment=10), END)
    assert other.bonus == base.bonus and other.missing_metrics == []


def test_entered_value_for_derived_metric_is_ignored():
    st = _with_derived_cost(acct(300000, expenses=15000))
    st.metrics["cost_percent"] = MetricValue(999, "")
    assert calculate_month(st, END).metric_values["cost_percent"] == pytest.approx(5.0)


# ── engine: fixed salary only ────────────────────────────────────────────────
def test_fixed_salary_department_has_no_kpi_and_closes_cleanly():
    rules = build_rules("fixed_salary", "Разработка", 150000, "₽")
    st = MonthState(month="2026-11", rules=rules, start_date="2026-11-01")
    open_calc = calculate_month(st, parse_ts("2026-11-15T12:00:00.000Z"))
    assert open_calc.has_kpi is False and open_calc.bonus == 0 and open_calc.warnings == []
    st.closure = Closure(END, "HR", "ok")
    done = calculate_month(st, END)
    assert not done.provisional and done.total == 150000


# ── schema ───────────────────────────────────────────────────────────────────
def _data(**tweak):
    d = load_template("accounting_olesya").model_dump(mode="json")
    d.update(tweak)
    return d


def test_schema_rejects_scoring_by_derived_metric_and_bad_ratio_refs():
    d = _data()
    d["metrics"].append({
        "key": "cost_percent", "label": "Кост", "unit": "%", "min_value": 0, "max_value": 100,
        "ratio": {"numerator": "expenses", "denominator": "spend", "multiplier": 100},
    })
    d["blocks"][0]["scoring"]["metric"] = "cost_percent"
    with pytest.raises(ValidationError):
        Rules.model_validate(d)
    d["blocks"][0]["scoring"]["metric"] = "spend"
    d["metrics"][-1]["ratio"]["denominator"] = "nope"
    with pytest.raises(ValidationError):
        Rules.model_validate(d)


def test_cap_still_enforced_for_task_based_departments():
    d = load_template("finance_notion5").model_dump(mode="json")
    d["bonus_cap"] = 100
    with pytest.raises(ValidationError):
        Rules.model_validate(d)


def test_build_rules_currency_handling():
    assert build_rules("fixed_salary", "Dev", 1000, "$").currency == "$"
    r = build_rules("accounting_olesya", "A", 90000, "₽")
    assert (r.currency, r.fixed_cur, r.fixed) == ("$", "₽", 90000)
    assert build_rules("accounting_olesya", "A", 900, "$").mixed_currency is False
    with pytest.raises(ValueError):
        build_rules("nope", "A", 1, "₽")


# ── rules editor: rate, norm, weight ─────────────────────────────────────────
def _form(**over):
    f = {"fixed": "80000", "bonus_cap": "", "rate_1": "0.25"}
    f.update(over)
    return f


def test_editor_sets_rate_norm_weight_and_keeps_cap_empty():
    rules = load_template("accounting_olesya")
    e = parse_edits(_form(target_spend="350000", weight_spend="2,5", rate_1="0.3"), rules)
    new = apply_edits(rules, e)
    assert new.bonus_cap is None and new.blocks[0].scoring.rate == pytest.approx(0.003)
    metrics = {m.key: m for m in new.metrics}
    assert metrics["spend"].target == 350000 and metrics["spend"].weight == 2.5
    text = "; ".join(diff_rules(rules, new))
    assert "ставка" in text and "норматив" in text and "вес" in text
    cleared = apply_edits(new, parse_edits(_form(target_spend=""), new))
    assert {m.key: m for m in cleared.metrics}["spend"].target is None


def test_editor_validation():
    rules = load_template("accounting_olesya")
    for bad in ({"rate_1": "0"}, {"rate_1": "101"}, {"rate_1": "abc"}, {"target_spend": "-1"}):
        with pytest.raises(EditError):
            parse_edits(_form(**bad), rules)
    finance = load_template("finance_notion5")
    with pytest.raises(EditError):                              # task-based departments must keep a cap
        parse_edits({"fixed": "1", "bonus_cap": "", **{f"amount_{b.id}": "0" for b in finance.blocks},
                     **{f"time_{k}": v for k, v in finance.times.items()}}, finance)


# ── admin UI ─────────────────────────────────────────────────────────────────
@pytest.fixture()
def admin(db):
    s = db[0]
    s.add(User(email="a@x.io", password_hash=hash_password("pass-word-1"), role="admin", status="active"))
    s.commit()


def _create(client, **over):
    data = {"name": "Аккаунтинг", "type": "accounting_olesya", "salary": "80000", "salary_currency": "₽",
            "kpi_holder": "Олеся"}
    data.update(over)
    return client.post("/admin/departments", data=data, follow_redirects=False)


def test_only_admins_manage_departments(client, db, admin):
    for who in ("f@x.io", "e@x.io"):
        client.cookies.clear()
        _login(client, who)
        assert client.get("/admin/departments").status_code == 403
        assert _create(client).status_code == 403
        assert client.post("/admin/departments/1/archive").status_code == 403


def test_admin_creates_department_from_type(client, db, admin):
    s = db[0]
    _login(client, "a@x.io")
    page = client.get("/admin/departments")
    assert page.status_code == 200 and "Процент от показателя" in page.text and "Только оклад" in page.text
    r = _create(client)
    assert r.status_code == 303 and r.headers["location"] == "/d/akkaunting"
    s.expire_all()
    d = s.scalar(select(Department).where(Department.slug == "akkaunting"))
    rules = Rules.model_validate(d.rules_json)
    assert (d.name, d.kpi_holder, d.active, d.rules_version) == ("Аккаунтинг", "Олеся", True, 1)
    assert rules.fixed == 80000 and rules.fixed_cur == "₽" and rules.bonus_cap is None
    assert s.scalar(select(RuleVersion).where(RuleVersion.department_id == d.id)).source == "manual"
    assert s.scalar(select(AuditLog).where(AuditLog.action == "department_create")) is not None
    assert _create(client, name="Аккаунтинг").headers["location"] == "/d/akkaunting-2"   # slug auto-deduplicated


@pytest.mark.parametrize("over,msg", [({"name": "  "}, "Название"), ({"slug": "Bad Slug!"}, "Адрес"),
                                       ({"slug": "finance"}, "уже есть"), ({"salary": "abc"}, "Оклад"),
                                       ({"salary": "-5"}, "Оклад"), ({"salary_currency": "€"}, "Валюта"),
                                       ({"type": "nope"}, "тип")])
def test_create_validation_errors_are_flashed(client, db, admin, over, msg):
    s = db[0]
    _login(client, "a@x.io")
    before = s.scalar(select(Department.id).order_by(Department.id.desc()))
    r = _create(client, **over)
    assert r.status_code == 303 and r.headers["location"] == "/admin/departments"
    assert msg in client.get("/admin/departments").text
    s.expire_all()
    assert s.scalar(select(Department.id).order_by(Department.id.desc())) == before


def test_archive_hides_department_and_restore_brings_it_back(client, db, admin):
    s, dept, rec, maker = db
    _login(client, "a@x.io")
    assert 'href="/d/finance"' in client.get("/dashboard").text
    assert client.post(f"/admin/departments/{dept.id}/archive", follow_redirects=False).status_code == 303
    assert 'href="/d/finance"' not in client.get("/dashboard").text
    assert client.get("/d/finance").status_code == 404
    assert "в архиве" in client.get("/admin/departments").text
    client.cookies.clear()
    _login(client, "e@x.io")
    assert "в архиве" in client.get("/w").text                  # assigned employee gets a message, not a 404
    client.cookies.clear()
    _login(client, "a@x.io")
    client.post(f"/admin/departments/{dept.id}/restore")
    assert client.get("/d/finance").status_code == 200
    actions = {a.action for a in s.scalars(select(AuditLog))}
    assert {"department_archive", "department_restore"} <= actions


def test_rename_keeps_slug(client, db, admin):
    s, dept, rec, maker = db
    _login(client, "a@x.io")
    client.post(f"/admin/departments/{dept.id}", data={"name": "Финансы и учёт", "kpi_holder": "Даниил"})
    s.expire_all()
    d = s.get(Department, dept.id)
    assert d.name == "Финансы и учёт" and d.slug == "finance"


def test_accounting_department_end_to_end(client, db, admin, monkeypatch):
    from app.config import settings
    from app.services import spend_sheet
    s = db[0]
    cur = current_month()
    monkeypatch.setattr(settings, "SPEND_SHEET_AUTO", True)
    monkeypatch.setattr(spend_sheet, "fetch_spend_for_month",
                        lambda month: spend_sheet.SheetSpend(300000.0, 5, "Спенд", "KPI"))
    _login(client, "a@x.io")
    _create(client)
    assert client.post("/d/akkaunting/months", data={"month": cur, "start_date": f"{cur}-01"},
                       follow_redirects=False).status_code == 303
    page = client.get("/d/akkaunting")
    assert page.status_code == 200
    assert "Ввод показателей" not in page.text and 'name="metric_spend"' not in page.text
    # Bonus & spend now live inside Обзор (no separate «Бонус и показатели» tab)
    assert '<span class="sidebar-label">Бонус и показатели</span>' not in page.text
    assert 'data-pane="forecast"' not in page.text
    assert "Подтверждённый коммерческий спенд" in page.text
    assert "Подробная статистика по заявкам" in page.text
    assert 'id="buying-requests"' in page.text
    assert "<details class=\"card req-panel\" id=\"buying-requests\" open" in page.text
    assert "Выполнение заявок баинга" in page.text
    assert "300 000" in page.text and "750" in page.text and "80 000" in page.text
    dept_id = s.scalar(select(Department.id).where(Department.slug == "akkaunting"))
    s.expire_all()
    rec = s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept_id, MonthRecord.month == cur))
    assert rec.metrics_json["spend"]["value"] == 300000.0
    assert "Google Таблица «KPI»" in rec.metrics_json["spend"]["evidence"]
    # Legacy fulfilment_percent remains in rules schema even though hidden in UI
    assert any(m["key"] == "fulfilment_percent" for m in rec.rules_json["metrics"])
    # rules editor exposes the rate and spend target
    editor = client.get("/d/akkaunting/rules").text
    assert 'name="rate_1"' in editor and 'name="target_spend"' in editor and 'placeholder="без потолка"' in editor
    r = client.post("/d/akkaunting/rules", follow_redirects=False, data={
        "month": cur, "scope": "both", "reason": "Норматив выполнения", "revision": "-1", "fixed": "80000",
        "bonus_cap": "", "rate_1": "0.25"})
    assert r.status_code in (303, 400)
    # employee (Olesya) sees her numbers read-only on the workspace
    s.add(User(email="o@x.io", password_hash=hash_password("pass-word-1"), role="employee", status="active",
               department_id=s.scalar(select(Department.id).where(Department.slug == "akkaunting")), full_name="Олеся"))
    s.commit()
    client.cookies.clear()
    _login(client, "o@x.io")
    ws = client.get("/w/akkaunting")
    assert ws.status_code == 200 and "750" in ws.text and "Ввод показателей" not in ws.text
    assert "Подробная статистика по заявкам" in ws.text
    assert "Выполнение заявок баинга" in ws.text
    assert 'data-pane="forecast"' not in ws.text
    assert "Предварительно" not in ws.text
    assert "Вне норматива" not in ws.text
    client.cookies.clear()
    _login(client, "a@x.io")
    dash = client.get("/dashboard").text
    assert "750" in dash and "Заявок за месяц:" in dash
    assert "Выполнение заявок баинга" not in dash


def test_accounting_spend_sync_from_sheet_updates_bonus(client, db, admin, monkeypatch):
    from app.config import settings
    from app.services import spend_sheet
    s = db[0]
    cur = current_month()
    monkeypatch.setattr(settings, "SPEND_SHEET_AUTO", True)
    _login(client, "a@x.io")
    _create(client)
    client.post("/d/akkaunting/months", data={"month": cur, "start_date": f"{cur}-01"},
                follow_redirects=False)
    monkeypatch.setattr(spend_sheet, "fetch_spend_for_month",
                        lambda month: spend_sheet.SheetSpend(300000.0, 5, "Спенд", "KPI"))
    page = client.get(f"/d/akkaunting?month={cur}").text
    assert "Подтянуть «Спенд итого»" not in page  # no manual button
    assert "Ввод показателей" not in page
    assert "750" in page and "80 000" in page
    s.expire_all()
    dept_id = s.scalar(select(Department.id).where(Department.slug == "akkaunting"))
    rec = s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept_id, MonthRecord.month == cur))
    assert rec.metrics_json["spend"]["value"] == 300000.0
    assert "Google Таблица «KPI»" in rec.metrics_json["spend"]["evidence"]
    assert s.scalar(select(AuditLog).where(AuditLog.action == "metrics_sheet")) is not None


def test_accounting_spend_sync_reports_sheet_error(client, db, admin, monkeypatch):
    from app.config import settings
    from app.services import spend_sheet
    s = db[0]
    cur = current_month()
    monkeypatch.setattr(settings, "SPEND_SHEET_AUTO", True)
    _login(client, "a@x.io")
    _create(client)
    client.post("/d/akkaunting/months", data={"month": cur, "start_date": f"{cur}-01"},
                follow_redirects=False)
    dept_id = s.scalar(select(Department.id).where(Department.slug == "akkaunting"))
    rec = s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept_id, MonthRecord.month == cur))

    def fail(month):
        raise spend_sheet.SheetError(f"В таблице нет строки за {month}.")

    monkeypatch.setattr(spend_sheet, "fetch_spend_for_month", fail)
    r = client.get(f"/d/akkaunting?month={cur}")
    assert r.status_code == 200
    assert f"В таблице нет строки за {cur}" in r.text
    s.expire_all()
    assert not (s.get(MonthRecord, rec.id).metrics_json or {}).get("spend")


def test_existing_accounting_month_drops_retired_inputs(db):
    s = db[0]
    rules = load_template("accounting_olesya").model_dump(mode="json")
    rules["metrics"] += [
        {"key": "expenses", "label": "Учитываемые расходы направления", "unit": "$",
         "min_value": 0, "max_value": 100000000, "require_evidence": False, "evidence_label": "Состав расходов"},
        {"key": "cost_percent", "label": "Кост направления", "unit": "%", "min_value": 0, "max_value": 100,
         "direction": "lower", "ratio": {"numerator": "expenses", "denominator": "spend", "multiplier": 100}},
    ]
    rules["warnings"] = [
        "Расходы направления и выполнение заявок только отслеживаются и на бонус не влияют.",
        *rules["warnings"][2:],
    ]
    Rules.model_validate(rules)
    dept = Department(slug="akkaunting", name="Аккаунтинг", rules_json=rules)
    s.add(dept)
    s.flush()
    s.add(MonthRecord(department_id=dept.id, month="2026-12", start_date="2026-12-01", rules_json=rules))
    s.commit()
    bootstrap(s)
    s.expire_all()
    stored = s.scalar(select(Department).where(Department.slug == "akkaunting"))
    month = s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept.id))
    assert {m["key"] for m in stored.rules_json["metrics"]} == {"spend", "fulfilment_percent"}
    assert {m["key"] for m in month.rules_json["metrics"]} == {"spend", "fulfilment_percent"}
    warnings = " ".join(month.rules_json["warnings"])
    assert "Расходы направления" not in warnings and "Выполнение заявок" in warnings


def test_bootstrap_restores_fulfilment_metric_when_missing(db):
    s = db[0]
    rules = load_template("accounting_olesya").model_dump(mode="json")
    rules["metrics"] = [m for m in rules["metrics"] if m["key"] != "fulfilment_percent"]
    rules["warnings"] = [w for w in rules["warnings"] if "Выполнение заявок" not in w]
    Rules.model_validate(rules)
    dept = Department(slug="akkaunting", name="Аккаунтинг", rules_json=rules)
    s.add(dept)
    s.flush()
    s.add(MonthRecord(department_id=dept.id, month="2026-12", start_date="2026-12-01", rules_json=rules))
    s.commit()

    bootstrap(s)
    bootstrap(s)
    s.expire_all()
    stored = s.scalar(select(Department).where(Department.slug == "akkaunting"))
    month = s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept.id))
    assert [m["key"] for m in stored.rules_json["metrics"]] == ["spend", "fulfilment_percent"]
    assert [m["key"] for m in month.rules_json["metrics"]] == ["spend", "fulfilment_percent"]
    assert sum("Выполнение заявок" in w for w in stored.rules_json["warnings"]) == 1
    assert sum("Выполнение заявок" in w for w in month.rules_json["warnings"]) == 1


def test_fixed_salary_department_pages_render(client, db, admin):
    cur = current_month()
    _login(client, "a@x.io")
    _create(client, name="Разработка", type="fixed_salary", salary="150000", kpi_holder="")
    client.post("/d/razrabotka/months", data={"month": cur, "start_date": f"{cur}-01"})
    for url in ("/d/razrabotka", "/d/razrabotka/rules", "/w/razrabotka", "/dashboard"):
        r = client.get(url)
        assert r.status_code == 200, url
    board = client.get("/d/razrabotka").text.split('id="self-work"', 1)[1]
    assert 'data-col="todo"' in board and 'data-col="in_progress"' in board and 'data-col="done"' in board
    assert "150 000" in client.get("/dashboard").text


# ── fixed salary: founder tasks still move the bonus ─────────────────────────
def test_fixed_salary_bonus_comes_only_from_founder_tasks():
    from app.engine import TaskAdjustment
    rules = build_rules("fixed_salary", "Разработка", 150000, "₽")
    assert rules.bonus_cap is None
    st = MonthState(month="2026-11", rules=rules, start_date="2026-11-01", closure=Closure(END, "HR", "ok"))
    done = TaskAdjustment("Релиз", "strategic", plus=20000, status="done")
    missed = TaskAdjustment("Отчёт", "custom", minus=5000, status="missed")
    r = calculate_month(st, END, adjustments=[done])
    assert r.bonus == 20000 and r.total == 170000 and not r.provisional
    assert calculate_month(st, END, adjustments=[done, missed]).bonus == 15000
    r0 = calculate_month(st, END, adjustments=[missed])
    assert r0.bonus == 0 and r0.total == 150000                  # a miss never pushes pay below the salary
    pending = TaskAdjustment("Фича", "custom", status="pending")
    assert calculate_month(st, END, adjustments=[pending]).provisional


def test_fixed_salary_department_shows_task_bonus(client, db, admin):
    from app.models import StrategicTask
    s = db[0]
    cur = current_month()
    _login(client, "a@x.io")
    _create(client, name="Разработка", type="fixed_salary", salary="150000", kpi_holder="")
    client.post("/d/razrabotka/months", data={"month": cur, "start_date": f"{cur}-01"})
    dept_id = s.scalar(select(Department.id).where(Department.slug == "razrabotka"))
    s.add(StrategicTask(department_id=dept_id, title="Релиз v2", deadline=f"{cur}-28", status="done",
                        kpi_impact=True, bonus_amount=20000, penalty_amount=0))
    s.commit()
    page = client.get("/d/razrabotka").text
    assert "Оклад и бонус" in page and "20 000" in page and "150 000" in page
    # the rules editor accepts an empty cap for a department without scored blocks
    editor = client.get("/d/razrabotka/rules").text
    assert 'placeholder="без потолка"' in editor
    client.cookies.clear()
    s.add(User(email="d@x.io", password_hash=hash_password("pass-word-1"), role="employee", status="active",
               department_id=dept_id, full_name="Разработчик"))
    s.commit()
    _login(client, "d@x.io")
    assert "20 000" in client.get("/w/razrabotka").text


def test_fixed_salary_employee_describes_current_work_without_changing_pay(client, db, admin):
    from app.models import MonthRecord, Notification, WorkItem
    from app.services.months import safe_calc
    s = db[0]
    cur = current_month()
    _login(client, "a@x.io")
    _create(client, name="Разработка", type="fixed_salary", salary="150000", kpi_holder="")
    client.post("/d/razrabotka/months", data={"month": cur, "start_date": f"{cur}-01"})
    dept_id = s.scalar(select(Department.id).where(Department.slug == "razrabotka"))
    s.add(User(email="d@x.io", password_hash=hash_password("pass-word-1"), role="employee", status="active",
               department_id=dept_id, full_name="Разработчик"))
    s.commit()

    client.cookies.clear()
    _login(client, "d@x.io")
    page = client.get("/w/razrabotka")
    assert page.status_code == 200 and "Задачи" in page.text
    assert 'action="/w/razrabotka/work"' in page.text
    assert "Добавить задачу" in page.text and "Поставить задачу" not in page.text
    assert "kpi_impact" not in page.text and 'name="due_time"' not in page.text
    missing = client.post("/w/razrabotka/work", data={"title": "Релиз"}, follow_redirects=True)
    assert "Описание" in missing.text
    s.expire_all()
    assert s.scalar(select(WorkItem)) is None

    saved = client.post("/w/razrabotka/work", data={
        "title": "Релиз API", "detail": "Собираю эндпоинт выгрузки для отчёта.",
    }, follow_redirects=True)
    assert "Релиз API" in saved.text and "Собираю эндпоинт выгрузки для отчёта." in saved.text
    s.expire_all()
    item = s.scalar(select(WorkItem).where(WorkItem.department_id == dept_id))
    assert item.status == "todo" and item.author_name == "Разработчик" and item.deadline is None
    bad = client.post("/w/razrabotka/work", data={"title": "X", "detail": "Y", "deadline": "31.12"},
                      follow_redirects=True)
    assert "некорректная дата" in bad.text
    started = client.post(f"/w/razrabotka/work/{item.id}/status", data={"status": "in_progress"},
                          follow_redirects=False)
    assert started.status_code == 303
    s.expire_all()
    assert s.scalar(select(WorkItem).where(WorkItem.id == item.id)).status == "in_progress"
    done = client.post(f"/w/razrabotka/work/{item.id}/status", data={"status": "done"}, follow_redirects=False)
    assert done.status_code == 303
    s.expire_all()
    rec = s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept_id, MonthRecord.month == cur))
    calc, error = safe_calc(s, rec)
    assert error is None and calc.bonus == 0 and calc.total == 150000
    assert s.scalar(select(WorkItem).where(WorkItem.id == item.id)).status == "done"
    assigned = client.post("/w/razrabotka/work", data={
        "title": "Себе в KPI", "detail": "Нельзя назначить", "kpi_impact": "on", "bonus_amount": "10",
    }, follow_redirects=True)
    assert "только фаундер" in assigned.text
    s.expire_all()
    assert s.scalar(select(WorkItem).where(WorkItem.title == "Себе в KPI")) is None
    assert s.scalar(select(CustomTask).where(CustomTask.title == "Себе в KPI")) is None

    client.cookies.clear()
    _login(client, "f@x.io")
    founder = client.get("/d/razrabotka")
    assert "Релиз API" in founder.text and "Собираю эндпоинт выгрузки для отчёта." in founder.text
    assert "Сделано" in founder.text and 'action="/w/razrabotka/work"' not in founder.text
    assert client.post("/w/razrabotka/work", data={"title": "Чужая", "detail": "Не от фаундера"},
                       follow_redirects=False).status_code == 403
    assert s.scalar(select(Notification).where(Notification.kind == "work", Notification.title.contains("Релиз API")))

    client.cookies.clear()
    _login(client, "e@x.io")
    finance = client.get("/w/finance")
    assert "Поставить задачу" not in finance.text and "Добавить задачу" in finance.text
    assert 'action="/w/finance/work"' in finance.text and 'action="/d/finance/work"' not in finance.text
    assert finance.text.index('id="today"') < finance.text.index('id="work"')
    created = client.post("/w/finance/work", data={
        "title": "Своя задача", "detail": "Работаю над своим направлением",
    }, follow_redirects=True)
    assert "Своя задача" in created.text
    s.expire_all()
    own = s.scalar(select(WorkItem).where(WorkItem.title == "Своя задача"))
    assert own is not None and not own.assigned and own.author_name
    kpi = client.post("/w/finance/work", data={
        "title": "Себе KPI", "detail": "Нельзя", "kpi_impact": "on",
    }, follow_redirects=True)
    assert "только фаундер" in kpi.text
    s.expire_all()
    assert s.scalar(select(WorkItem).where(WorkItem.title == "Себе KPI")) is None


def test_accounting_employee_can_self_assign_without_kpi(client, db, admin):
    s = db[0]
    cur = current_month()
    _login(client, "a@x.io")
    _create(client)
    client.post("/d/akkaunting/months", data={"month": cur, "start_date": f"{cur}-01"})
    dept_id = s.scalar(select(Department.id).where(Department.slug == "akkaunting"))
    s.add(User(email="o@x.io", password_hash=hash_password("pass-word-1"), role="employee", status="active",
               department_id=dept_id, full_name="Олеся"))
    s.commit()

    client.cookies.clear()
    _login(client, "o@x.io")
    page = client.get("/w/akkaunting").text
    assert "Добавить задачу" in page and "Поставить задачу" not in page
    assert 'action="/w/akkaunting/work"' in page and 'action="/d/akkaunting/work"' not in page
    assert client.post("/d/akkaunting/work", data={
        "title": "Себе", "detail": "Назначаю себе", "deadline": "2030-01-05",
    }, follow_redirects=False).status_code == 403
    created = client.post("/w/akkaunting/work", data={
        "title": "Сверка заявок", "detail": "Разбираю реестр баинга.",
    }, follow_redirects=True)
    assert "Сверка заявок" in created.text
    s.expire_all()
    item = s.scalar(select(WorkItem).where(WorkItem.title == "Сверка заявок"))
    assert item is not None and not item.assigned and item.author_name == "Олеся"
    refused = client.post("/w/akkaunting/work", data={
        "title": "Себе KPI", "detail": "Нельзя", "kpi_impact": "on",
    }, follow_redirects=True)
    assert "только фаундер" in refused.text
    s.expire_all()
    assert s.scalar(select(WorkItem).where(WorkItem.title == "Себе KPI")) is None
    assert s.scalar(select(CustomTask).where(CustomTask.title == "Себе KPI")) is None


def test_overview_board_combines_self_and_founder_tasks_with_labels(client, db, admin):
    cur = current_month()
    client.cookies.clear()
    _login(client, "f@x.io")
    created = client.post("/d/finance/work", data={
        "title": "Задача фаундера", "detail": "Сделать отчёт", "deadline": f"{cur}-05",
    }, follow_redirects=False)
    assert created.status_code == 303

    client.cookies.clear()
    _login(client, "e@x.io")
    own = client.post("/w/finance/work", data={
        "title": "Своя задача", "detail": "Проверить реестр",
    }, follow_redirects=False)
    assert own.status_code == 303

    page = client.get("/w/finance").text
    board = page.split('id="self-work"', 1)[1].split('</section>', 1)[0]
    assert "Задача фаундера" in board and "Своя задача" in board
    assert "От фаундера" in board and "Своя" in board
    assert 'data-pane="custom"' not in page

    client.cookies.clear()
    _login(client, "f@x.io")
    founder_board = client.get("/d/finance").text.split('id="self-work"', 1)[1].split('</section>', 1)[0]
    assert "Задача фаундера" in founder_board and "Своя задача" in founder_board
    assert "От фаундера" in founder_board and "Своя" in founder_board
    assert 'data-pane="custom"' not in client.get("/d/finance").text


def test_employee_can_only_change_own_self_created_task(client, db, admin):
    from app.models import WorkItem
    s = db[0]
    client.cookies.clear()
    _login(client, "e@x.io")
    created = client.post("/w/finance/work", data={
        "title": "Своя проверка", "detail": "Смотрю реестр",
    }, follow_redirects=False)
    assert created.status_code == 303
    s.expire_all()
    item = s.scalar(select(WorkItem).where(WorkItem.title == "Своя проверка"))
    assert item is not None and not item.assigned

    author_page = client.get("/w/finance").text
    assert f"/w/finance/work/{item.id}/status" in author_page
    assert f"/w/finance/work/{item.id}/edit" in author_page
    client.post(f"/w/finance/work/{item.id}/status", data={"status": "in_progress"}, follow_redirects=False)
    s.expire_all()
    assert s.get(WorkItem, item.id).status == "in_progress"

    dept_id = s.scalar(select(Department.id).where(Department.slug == "finance"))
    s.add(User(email="colleague@x.io", password_hash=hash_password("pass-word-1"), role="employee",
               status="active", department_id=dept_id, full_name="Коллега"))
    s.commit()
    client.cookies.clear()
    _login(client, "colleague@x.io")
    page = client.get("/w/finance").text
    assert "Своя проверка" in page
    assert f"/w/finance/work/{item.id}/status" not in page
    assert f"/w/finance/work/{item.id}/edit" not in page
    assert f"/w/finance/work/{item.id}/delete" not in page
    client.post(f"/w/finance/work/{item.id}/status", data={"status": "done"}, follow_redirects=False)
    client.post(f"/w/finance/work/{item.id}/edit", data={"title": "Чужая", "detail": "x"}, follow_redirects=False)
    client.post(f"/w/finance/work/{item.id}/delete", follow_redirects=False)
    s.expire_all()
    kept = s.get(WorkItem, item.id)
    assert kept is not None and kept.title == "Своя проверка" and kept.status == "in_progress"


def test_accounting_founder_assignment_is_listed_as_new(client, db, admin):
    cur = current_month()
    _login(client, "a@x.io")
    _create(client)
    client.post("/d/akkaunting/months", data={"month": cur, "start_date": f"{cur}-01"})
    client.cookies.clear()
    _login(client, "f@x.io")
    # 1. Assign regular task via /work
    created = client.post("/d/akkaunting/work", data={
        "title": "Выдать аккаунты", "detail": "Закрыть заявки баинга", "deadline": "2030-01-05",
    }, follow_redirects=False)
    assert created.status_code == 303
    page = client.get("/d/akkaunting").text
    assert 'id="self-work"' in page
    overview = page.split('id="self-work"', 1)[1].split('data-pane="strategic"', 1)[0]
    assert 'data-col="todo"' in overview and 'data-col="in_progress"' in overview and 'data-col="done"' in overview
    todo = overview.split('data-col="todo"', 1)[1].split('data-col="in_progress"', 1)[0]
    assert "Выдать аккаунты" in todo

    # 2. Assign KPI task via the single unified form on the board (/work with kpi_impact)
    kpi_created = client.post("/d/akkaunting/work", data={
        "title": "Настроить инфраструктуру", "detail": "Проверить прогрев", "deadline": "2030-01-07",
        "due_time": "18:00", "kpi_impact": "on", "bonus_amount": "50", "penalty_amount": "10",
    }, follow_redirects=False)
    assert kpi_created.status_code == 303
    page = client.get("/d/akkaunting").text
    todo = page.split('data-col="todo"', 1)[1].split('data-col="in_progress"', 1)[0]
    assert "Настроить инфраструктуру" in todo
    assert "KPI: +50" in todo
    assert 'data-kpi-fields hidden>+ если выполнена' in page
    assert "Проверить прогрев" in todo
    assert "Открыть в «Задачи от фаундера»" not in todo

    # 3. Inline edit/delete from the board keeps the founder on #work
    s = db[0]
    custom = s.scalar(select(CustomTask).where(CustomTask.title == "Настроить инфраструктуру"))
    assert custom is not None and custom.kpi_impact is True
    edited = client.post(f"/d/akkaunting/custom-tasks/{custom.id}/edit", data={
        "from": "work", "title": "Настроить инфраструктуру v2", "due_date": "2030-01-08", "due_time": "19:00",
        "detail": "Обновлённое описание", "kpi_impact": "on", "bonus_amount": "60", "penalty_amount": "15",
    }, follow_redirects=False)
    assert edited.status_code == 303
    assert edited.headers["location"].endswith("#work")


def test_assignment_form_accepts_a_link_or_a_file(client, db, admin, monkeypatch, tmp_path):
    monkeypatch.setattr("app.services.attachments.UPLOAD_ROOT", tmp_path)
    s = db[0]
    cur = current_month()
    _login(client, "a@x.io")
    _create(client)
    client.post("/d/akkaunting/months", data={"month": cur, "start_date": f"{cur}-01"})
    client.cookies.clear()
    _login(client, "f@x.io")

    page = client.get("/d/akkaunting").text
    assert 'enctype="multipart/form-data"' in page
    assert '<details class="wide attachment-fold">' in page
    assert 'name="attachment_url"' in page and 'name="attachment_file"' in page

    link = "https://docs.google.com/spreadsheets/d/example/edit"
    created = client.post("/d/akkaunting/work", data={
        "title": "Ссылка", "detail": "Таблица", "deadline": "2030-01-05", "attachment_url": link,
    }, follow_redirects=False)
    assert created.status_code == 303
    s.expire_all()
    item = s.scalar(select(WorkItem).where(WorkItem.title == "Ссылка"))
    assert item.attachment_url == link and item.attachment_name == "Google Таблица"
    todo = client.get("/d/akkaunting").text.split('data-col="todo"', 1)[1].split('data-col="in_progress"', 1)[0]
    assert link in todo and "Google Таблица" in todo

    uploaded = client.post("/d/akkaunting/work", data={
        "title": "Файл", "detail": "Бриф", "deadline": "2030-01-06", "due_time": "18:00",
        "kpi_impact": "on", "bonus_amount": "10", "penalty_amount": "0",
        "attachment_url": "https://example.test/ignored",
    }, files={"attachment_file": ("brief.pdf", b"%PDF-1.4", "application/pdf")}, follow_redirects=False)
    assert uploaded.status_code == 303
    s.expire_all()
    custom = s.scalar(select(CustomTask).where(CustomTask.title == "Файл"))
    assert custom.attachment_name == "brief.pdf"
    assert custom.attachment_url.startswith("/uploads/akkaunting/")
    assert (tmp_path / "akkaunting").is_dir()
    assert b"%PDF-1.4" in next((tmp_path / "akkaunting").iterdir()).read_bytes()
    assert "brief.pdf" in client.get("/d/akkaunting").text

    refused = client.post("/d/akkaunting/work", data={
        "title": "Плохая ссылка", "detail": "нет", "attachment_url": "javascript:alert(1)",
    }, follow_redirects=True)
    assert "действительную ссылку" in refused.text
    s.expire_all()
    assert s.scalar(select(WorkItem).where(WorkItem.title == "Плохая ссылка")) is None


def test_founder_assigns_work_with_deadline_and_dashboard_shows_in_progress(client, db, admin):
    from app.models import WorkItem
    s = db[0]
    cur = current_month()
    _login(client, "a@x.io")
    _create(client, name="Разработка", type="fixed_salary", salary="150000", kpi_holder="")
    client.post("/d/razrabotka/months", data={"month": cur, "start_date": f"{cur}-01"})
    dept_id = s.scalar(select(Department.id).where(Department.slug == "razrabotka"))
    s.add(User(email="d@x.io", password_hash=hash_password("pass-word-1"), role="employee", status="active",
               department_id=dept_id, full_name="Разработчик"))
    s.commit()

    client.post("/d/razrabotka/work", data={"title": "Новая А", "detail": "ещё не начата", "deadline": "2030-01-05"})
    client.post("/d/razrabotka/work", data={"title": "Идёт Б", "detail": "Описание задачи Б"})
    client.post("/d/razrabotka/work", data={"title": "Готово В", "detail": "d"})
    s.expire_all()
    items = {i.title: i for i in s.scalars(select(WorkItem))}
    assert items["Новая А"].status == "todo" and items["Новая А"].deadline == "2030-01-05"
    client.cookies.clear()
    _login(client, "d@x.io")
    client.post(f"/w/razrabotka/work/{items['Идёт Б'].id}/status", data={"status": "in_progress"})
    client.post(f"/w/razrabotka/work/{items['Готово В'].id}/status", data={"status": "in_progress"})
    client.post(f"/w/razrabotka/work/{items['Готово В'].id}/status", data={"status": "done"})
    client.cookies.clear()
    _login(client, "a@x.io")

    def card():
        text = client.get("/dashboard").text
        return text.split(">Разработка<", 1)[1].split("Открыть отдел", 1)[0]

    open_card = card()
    assert "Новые" not in open_card and "Новая А" not in open_card and "Просрочено" not in open_card
    assert "В работе" in open_card and "Идёт Б" in open_card and "Готово В" not in open_card
    assert 'class="info-mark"' in open_card and "Описание задачи Б" in open_card

    s.expire_all()
    late = s.scalar(select(WorkItem).where(WorkItem.title == "Новая А"))
    late.deadline = "2000-01-01"
    s.commit()
    late_card = card()
    assert "Просрочено" in late_card and "Новая А" in late_card and "Новые" not in late_card
    assert late_card.index("Просрочено") < late_card.index("В работе")
    assert late_card.index("Новая А") < late_card.index("Идёт Б")
    late.deadline = "2030-01-05"
    s.commit()

    client.cookies.clear()
    _login(client, "d@x.io")
    page = client.get("/w/razrabotka").text
    assert "Новая А" in page and "Дедлайн: 2030-01-05" in page and 'data-col="todo"' in page
    assert client.post("/d/razrabotka/work", data={"title": "Z", "detail": "z"},
                       follow_redirects=False).status_code == 403


def test_scheduled_dept_dashboard_lists_in_progress_founder_tasks(client, db):
    s = db[0]
    month = current_month()
    _login(client, "f@x.io")
    for title, detail in (("Ждёт старта", "ещё не в работе"), ("Идёт сверка", "Описание сверки")):
        assert client.post("/d/finance/custom-tasks", data={
            "title": title, "detail": detail, "due_date": f"{month}-28", "due_time": "18:00",
        }, follow_redirects=False).status_code == 303
    s.expire_all()
    task = s.scalar(select(CustomTask).where(CustomTask.title == "Идёт сверка"))
    task.status = "in_progress"
    s.commit()

    card = client.get("/dashboard").text.split(">Финансы<", 1)[1].split("Открыть отдел", 1)[0]
    assert "В работе" in card and "Идёт сверка" in card and "Описание сверки" in card
    assert 'class="info-mark"' in card and 'href="/d/finance#custom"' in card
    assert "Ждёт старта" not in card and "Нет задач в работе" not in card


def test_founder_can_correct_month_start_date(client, db, admin):
    from app.models import MonthRecord
    s = db[0]
    cur = current_month()
    _login(client, "a@x.io")
    _create(client, name="Разработка", type="fixed_salary", salary="150000", kpi_holder="")
    client.post("/d/razrabotka/months", data={"month": cur, "start_date": f"{cur}-01"})
    dept_id = s.scalar(select(Department.id).where(Department.slug == "razrabotka"))

    def rec():
        s.expire_all()
        return s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept_id, MonthRecord.month == cur))

    assert "Начало учёта" in client.get("/d/razrabotka").text
    r = client.post(f"/d/razrabotka/{cur}/start-date",
                    data={"start_date": f"{cur}-15", "revision": str(rec().revision)}, follow_redirects=False)
    assert r.status_code == 303 and rec().start_date == f"{cur}-15"
    audit = client.get("/d/razrabotka").text.split('id="audit"', 1)[1].split("</details>", 1)[0]
    assert "Начало учёта изменено" in audit and f"{cur}-01 → {cur}-15" in audit and "start_date" not in audit
    bad = client.post(f"/d/razrabotka/{cur}/start-date",
                      data={"start_date": "2000-01-01", "revision": str(rec().revision)}, follow_redirects=True)
    assert "внутри месяца" in bad.text and rec().start_date == f"{cur}-15"


def test_later_start_drops_submitted_tasks_out_of_kpi(client, db, admin, monkeypatch):
    from app.engine import generate_tasks
    from app.models import IssueRecord, MonthRecord, TaskSubmission
    from app.services.months import calculate_record, rules_of
    s = db[0]
    month = "2026-11"
    _login(client, "a@x.io")
    _create(client, name="Аналитика", type="analytics_daily", salary="1500", salary_currency="$", kpi_holder="Андрей")
    assert client.post("/d/analitika/months", data={"month": month, "start_date": f"{month}-01"},
                       follow_redirects=False).status_code == 303
    dept_id = s.scalar(select(Department.id).where(Department.slug == "analitika"))
    s.add(User(email="an@x.io", password_hash=hash_password("pass-word-1"), role="employee", status="active",
               department_id=dept_id, full_name="Андрей"))
    s.commit()

    def rec():
        s.expire_all()
        return s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept_id, MonthRecord.month == month))

    task = generate_tasks(month, rules_of(rec()), rec().start_date)[0]
    assert task.date.isoformat() == f"{month}-01"
    monkeypatch.setattr("app.services.actions.now_iso", lambda: "2026-11-01T10:00:00.000Z")
    client.cookies.clear()
    _login(client, "an@x.io")
    assert client.post(f"/w/analitika/{month}/submit", data={
        "task_id": task.id, "revision": str(rec().revision),
        "attachment_url": "https://docs.google.com/spreadsheets/d/analytics-daily/edit",
    }, follow_redirects=False).status_code == 303

    client.cookies.clear()
    _login(client, "a@x.io")
    assert client.post(f"/d/analitika/{month}/review", follow_redirects=False, data={
        "task_id": task.id, "decision": "accept", "revision": str(rec().revision),
        "check_complete": "yes", "check_accurate": "no", "comment": "Дубли",
    }).status_code == 303
    scored_at = "2026-11-01T12:00:00.000Z"
    before = calculate_record(s, rec(), scored_at)
    assert any(r.task.id == task.id and r.status == "violation" for r in before.task_results)
    assert before.potential_bonus == 1125

    moved = client.post(f"/d/analitika/{month}/start-date", data={
        "start_date": f"{month}-02", "revision": str(rec().revision),
    }, follow_redirects=False)
    assert moved.status_code == 303 and rec().start_date == f"{month}-02"
    assert s.scalar(select(TaskSubmission).where(TaskSubmission.task_id == task.id)) is not None
    after = calculate_record(s, rec(), scored_at)
    assert task.id not in {r.task.id for r in after.task_results}
    assert all(r.task.date.isoformat() >= f"{month}-02" for r in after.task_results)
    assert after.potential_bonus == 1500

    s.add(IssueRecord(month_id=rec().id, department_id=dept_id, date=f"{month}-01",
                      kind="report", severity="minor", description="раннее"))
    s.commit()
    blocked = client.post(f"/d/analitika/{month}/start-date", data={
        "start_date": f"{month}-10", "revision": str(rec().revision),
    }, follow_redirects=True)
    assert "есть замечания раньше" in blocked.text and "не влияют на KPI" in blocked.text
    assert rec().start_date == f"{month}-02"


# ── analytics: daily report, violation days -> share of bonus ────────────────
def _analytics_month(bad_days=0, late_days=0):
    from datetime import timedelta
    from app.engine import Submission, generate_tasks
    rules = load_template("analytics_daily")
    st = MonthState(month="2026-11", rules=rules, start_date="2026-11-01", closure=Closure(END, "HR", "ok"))
    tasks = generate_tasks("2026-11", rules, "2026-11-01")
    for i, t in enumerate(tasks):
        checks = {c.key: True for c in t.checks}
        at = t.deadline
        if i < bad_days:
            checks["accurate"] = False                    # founder marked the day "Нет"
        elif i < bad_days + late_days:
            at = t.deadline + timedelta(minutes=1)        # published after 14:00
        st.submissions[t.id] = Submission(t.id, at, checks, "", "Андрей")
    return st, tasks


def test_analytics_report_is_due_every_calendar_day_at_1400_msk():
    st, tasks = _analytics_month()
    assert len(tasks) == 30                               # all of November, weekends included
    assert {t.time for t in tasks} == {"14:00"} and tasks[0].deadline.isoformat().startswith("2026-11-01T11:00")


@pytest.mark.parametrize("bad,late,bonus", [(0, 0, 1500), (1, 0, 1125), (0, 1, 1125), (1, 1, 750), (2, 1, 375),
                                            (3, 1, 0), (6, 0, 0)])
def test_analytics_bonus_tiers_by_problem_days(bad, late, bonus):
    st, _ = _analytics_month(bad, late)
    r = calculate_month(st, END)
    assert r.bonus == bonus and r.total == 1500 + bonus and not r.provisional


def test_analytics_founder_ticks_checks_at_review_and_employee_only_submits(client, db, admin):
    from app.models import MonthRecord, TaskReview, TaskSubmission
    from app.services.months import safe_calc
    s = db[0]
    cur = current_month()
    _login(client, "a@x.io")
    _create(client, name="Аналитика", type="analytics_daily", salary="1500", salary_currency="$", kpi_holder="Андрей")
    client.post("/d/analitika/months", data={"month": cur, "start_date": f"{cur}-01"})
    dept_id = s.scalar(select(Department.id).where(Department.slug == "analitika"))
    s.add(User(email="an@x.io", password_hash=hash_password("pass-word-1"), role="employee", status="active",
               department_id=dept_id, full_name="Андрей"))
    s.commit()
    client.cookies.clear()
    _login(client, "an@x.io")
    ws = client.get("/w/analitika")
    assert ws.status_code == 200 and "Ключевые пункты проверки фаундером" in ws.text   # criteria listed, no tick boxes
    assert 'name="check_' not in ws.text
    assert "Вложение к задаче" in ws.text and "Ссылка на Google Таблицу" in ws.text
    rec = s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept_id))
    from app.services.months import rules_of
    from app.engine import generate_tasks
    task = generate_tasks(rec.month, rules_of(rec), rec.start_date)[0]
    sheet = "https://docs.google.com/spreadsheets/d/analytics-daily/edit"
    r = client.post(f"/w/analitika/{cur}/submit", data={
        "task_id": task.id, "revision": str(rec.revision), "attachment_url": sheet,
    }, follow_redirects=False)
    assert r.status_code == 303
    s.expire_all()
    submitted = s.scalar(select(TaskSubmission).where(TaskSubmission.task_id == task.id))
    assert submitted is not None and submitted.attachment_url == sheet
    assert submitted.attachment_name == "Google Таблица"
    client.cookies.clear()
    _login(client, "a@x.io")
    s.expire_all()
    rec = s.scalar(select(MonthRecord).where(MonthRecord.department_id == dept_id))
    r = client.post(f"/d/analitika/{cur}/review", follow_redirects=False, data={
        "task_id": task.id, "decision": "accept", "revision": str(rec.revision), "check_complete": "yes",
        "check_accurate": "no", "comment": "Дубли по поставщику"})
    assert r.status_code == 303
    s.expire_all()
    sub = s.scalar(select(TaskSubmission).where(TaskSubmission.task_id == task.id))
    assert sub.checks_json == {"complete": True, "accurate": False}


def test_employee_cannot_edit_or_delete_founder_assigned_work_item(client, db, admin):
    from app.models import WorkItem
    s = db[0]
    cur = current_month()
    _login(client, "a@x.io")
    _create(client, name="Разработка", type="fixed_salary", salary="150000", kpi_holder="")
    client.post("/d/razrabotka/months", data={"month": cur, "start_date": f"{cur}-01"})
    dept_id = s.scalar(select(Department.id).where(Department.slug == "razrabotka"))
    s.add(User(email="d@x.io", password_hash=hash_password("pass-word-1"), role="employee", status="active",
               department_id=dept_id, full_name="Разработчик"))
    s.commit()
    client.post("/d/razrabotka/work", data={"title": "От фаундера", "detail": "сделать", "deadline": ""},
                follow_redirects=False)
    item = s.scalar(select(WorkItem).where(WorkItem.title == "От фаундера"))
    assert item is not None and item.assigned

    for who in ("d@x.io", "a@x.io"):   # the employee, and a founder/admin looking at the employee screen
        client.cookies.clear()
        _login(client, who)
        page = client.get("/w/razrabotka").text
        assert f"/w/razrabotka/work/{item.id}/delete" not in page
        assert f"/w/razrabotka/work/{item.id}/edit" not in page
        assert f"/w/razrabotka/work/{item.id}/status" in page
        client.post(f"/w/razrabotka/work/{item.id}/delete", follow_redirects=False)
        client.post(f"/w/razrabotka/work/{item.id}/edit", data={"title": "x", "detail": "y"}, follow_redirects=False)
        s.expire_all()
        assert s.get(WorkItem, item.id).title == "От фаундера"
        assert s.get(WorkItem, item.id).status == "todo"

    client.cookies.clear()
    _login(client, "d@x.io")
    started = client.post(f"/w/razrabotka/work/{item.id}/status", data={"status": "in_progress"}, follow_redirects=False)
    assert started.status_code == 303
    s.expire_all()
    assert s.get(WorkItem, item.id).status == "in_progress"
    submitted = client.post(f"/w/razrabotka/work/{item.id}/status",
                            data={"status": "done", "comment": "готово"}, follow_redirects=False)
    assert submitted.status_code == 303
    s.expire_all()
    done_item = s.get(WorkItem, item.id)
    assert done_item.status == "done" and done_item.employee_comment == "готово" and not done_item.reviewed_by

    client.cookies.clear()
    _login(client, "a@x.io")
    founder_page = client.get("/d/razrabotka").text
    assert f"/d/razrabotka/work/{item.id}/delete" in founder_page
    assert f"/d/razrabotka/work/{item.id}/status" not in founder_page
    assert f"/d/razrabotka/work/{item.id}/review" in founder_page
    blank = client.post(f"/d/razrabotka/work/{item.id}/review",
                        data={"decision": "decline", "comment": ""}, follow_redirects=False)
    assert blank.status_code == 303
    s.expire_all()
    assert s.get(WorkItem, item.id).status == "done"
    client.post(f"/d/razrabotka/work/{item.id}/review",
                data={"decision": "comment", "comment": "ок, но проверьте цифры"}, follow_redirects=False)
    s.expire_all()
    commented = s.get(WorkItem, item.id)
    assert commented.status == "done" and commented.review_comment == "ок, но проверьте цифры"
    client.post(f"/d/razrabotka/work/{item.id}/review",
                data={"decision": "decline", "comment": "переделать"}, follow_redirects=False)
    s.expire_all()
    assert s.get(WorkItem, item.id).status == "in_progress"
    client.post(f"/d/razrabotka/work/{item.id}/status", data={"status": "todo"}, follow_redirects=False)
    s.expire_all()
    assert s.get(WorkItem, item.id).status == "in_progress"
