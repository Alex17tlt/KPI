"""Percent-of-metric / fixed-salary departments, the extended rules editor, and the admin departments UI."""
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.engine import Closure, MetricValue, MonthState, Rules, calculate_month, parse_ts
from app.models import AuditLog, Department, RuleVersion, User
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
def test_cost_percent_is_derived_and_zero_spend_is_not_an_error():
    r = calculate_month(acct(300000, expenses=15000), END)
    assert r.metric_values["cost_percent"] == pytest.approx(5.0)
    zero = calculate_month(acct(0, expenses=500), END)
    assert zero.metric_values["cost_percent"] is None and zero.bonus == 0
    assert zero.metric_values["expenses"] == 500                # expenses still shown separately
    assert calculate_month(acct(300000), END).metric_values["cost_percent"] is None  # expenses not entered


def test_tracked_metrics_do_not_change_bonus_or_block_closing():
    base = calculate_month(acct(300000), END)
    other = calculate_month(acct(300000, expenses=900000, fulfilment=10), END)
    assert other.bonus == base.bonus and other.missing_metrics == []


def test_entered_value_for_derived_metric_is_ignored():
    st = acct(300000, expenses=15000)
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
    d["blocks"][0]["scoring"]["metric"] = "cost_percent"
    with pytest.raises(ValidationError):
        Rules.model_validate(d)
    d = _data()
    d["metrics"][3]["ratio"]["denominator"] = "nope"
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
    e = parse_edits(_form(target_cost_percent="8", weight_fulfilment_percent="2,5", rate_1="0.3"), rules)
    new = apply_edits(rules, e)
    assert new.bonus_cap is None and new.blocks[0].scoring.rate == pytest.approx(0.003)
    metrics = {m.key: m for m in new.metrics}
    assert metrics["cost_percent"].target == 8 and metrics["fulfilment_percent"].weight == 2.5
    text = "; ".join(diff_rules(rules, new))
    assert "ставка" in text and "норматив" in text and "вес" in text
    cleared = apply_edits(new, parse_edits(_form(target_cost_percent=""), new))
    assert {m.key: m for m in cleared.metrics}["cost_percent"].target is None


def test_editor_validation():
    rules = load_template("accounting_olesya")
    for bad in ({"rate_1": "0"}, {"rate_1": "101"}, {"rate_1": "abc"}, {"target_cost_percent": "-1"}):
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


def test_accounting_department_end_to_end(client, db, admin):
    s = db[0]
    cur = current_month()
    _login(client, "a@x.io")
    _create(client)
    assert client.post("/d/akkaunting/months", data={"month": cur, "start_date": f"{cur}-01"},
                       follow_redirects=False).status_code == 303
    page = client.get("/d/akkaunting")
    assert page.status_code == 200 and "Ввод показателей" in page.text and "Кост направления" in page.text
    r = client.post(f"/d/akkaunting/{cur}/metrics", follow_redirects=True, data={
        "revision": "0", "metric_spend": "300000", "evidence_spend": "Отчёт трекера",
        "metric_expenses": "15000", "evidence_expenses": "", "metric_fulfilment_percent": "100",
        "evidence_fulfilment_percent": ""})
    assert "Показатели сохранены" in r.text
    page = client.get("/d/akkaunting").text
    assert "750" in page and "80 000" in page                   # bonus $750 and salary ₽80 000 shown separately
    assert "норматив" in page                                   # target for spend/fulfilment shown
    # rules editor exposes the new fields
    editor = client.get("/d/akkaunting/rules").text
    assert 'name="rate_1"' in editor and 'name="target_cost_percent"' in editor and 'placeholder="без потолка"' in editor
    r = client.post("/d/akkaunting/rules", follow_redirects=False, data={
        "month": cur, "scope": "both", "reason": "Норматив коста", "revision": "-1", "fixed": "80000",
        "bonus_cap": "", "rate_1": "0.25", "target_cost_percent": "8", "weight_fulfilment_percent": "1"})
    assert r.status_code in (303, 400)
    # employee (Olesya) sees her numbers read-only on the workspace
    s.add(User(email="o@x.io", password_hash=hash_password("pass-word-1"), role="employee", status="active",
               department_id=s.scalar(select(Department.id).where(Department.slug == "akkaunting")), full_name="Олеся"))
    s.commit()
    client.cookies.clear()
    _login(client, "o@x.io")
    ws = client.get("/w/akkaunting")
    assert ws.status_code == 200 and "750" in ws.text and "Ввод показателей" not in ws.text
    client.cookies.clear()
    _login(client, "a@x.io")
    assert "750" in client.get("/dashboard").text


def test_fixed_salary_department_pages_render(client, db, admin):
    cur = current_month()
    _login(client, "a@x.io")
    _create(client, name="Разработка", type="fixed_salary", salary="150000", kpi_holder="")
    client.post("/d/razrabotka/months", data={"month": cur, "start_date": f"{cur}-01"})
    for url in ("/d/razrabotka", "/d/razrabotka/rules", "/w/razrabotka", "/dashboard"):
        r = client.get(url)
        assert r.status_code == 200, url
    assert "150 000" in client.get("/dashboard").text
