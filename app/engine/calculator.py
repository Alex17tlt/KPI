"""Generic KPI calculator. Behaviour-compatible port of the original lib/kpi.ts."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from .calendar import (MONTHS_GEN, at_local, check_month, end_of_local_date,
                       first_date, iso, last_date, local_date, month_of, nominal_date, parse_date,
                       parse_ts, shift_month, utcnow)
from .schema import (AlsoCounts, Check, MetricScoring, MetricTier, PercentOfMetricScoring, Rules,
                     ViolationScoring, fmt_num)


# ── data ──────────────────────────────────────────────────────────────────────
@dataclass
class Task:
    id: str
    date: date
    time: str
    deadline: datetime
    title: str
    detail: str
    block: int
    kind: str
    checks: list[Check]
    zero_block_if_late: bool = False
    zero_reason: str = ""
    also_counts: list[AlsoCounts] = field(default_factory=list)

    @property
    def deadline_at(self) -> str:
        return iso(self.deadline)


@dataclass
class Submission:
    task_id: str
    at: datetime
    checks: dict[str, bool]
    comment: str = ""
    by: str = ""
    attachment_url: str = ""
    attachment_name: str = ""


@dataclass
class Issue:
    id: str
    date: str
    kind: str
    severity: str
    category: str = ""
    description: str = ""
    found_by: str = ""
    found_by_owner: bool = False
    corrected_before_sending: bool = False
    repeat: bool = False
    analysis: str = ""
    analysis_at: datetime | None = None
    created_at: str = ""
    voided: bool = False


@dataclass
class MetricValue:
    value: float | None = None
    evidence: str = ""


@dataclass
class Closure:
    at: datetime
    by: str = ""
    note: str = ""


@dataclass
class MonthState:
    month: str
    rules: Rules
    start_date: str
    submissions: dict[str, Submission] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)
    metrics: dict[str, MetricValue] = field(default_factory=dict)
    closure: Closure | None = None
    awaiting: set[str] = field(default_factory=set)  # submitted, founder has not accepted yet
    awaiting_at: dict[str, datetime] = field(default_factory=dict)  # when each awaiting task was submitted


@dataclass
class ViolationDetail:
    """Exact task or issue contributing to a block's violation count or zeroing."""
    kind: str  # task | issue
    title: str
    reason: str
    task_id: str = ""
    issue_id: str = ""
    date: str = ""
    deadline: datetime | None = None
    submitted_at: datetime | None = None
    failed_checks: list[str] = field(default_factory=list)
    zeroed: bool = False
    also_counts: bool = False
    source_block: int = 0
    awaiting: bool = False


@dataclass
class BlockResult:
    id: int
    name: str
    max: float
    violations: int
    coefficient: float
    earned: float
    potential: float
    pending: int
    reason: str
    violation_details: list[ViolationDetail] = field(default_factory=list)


@dataclass
class PenaltyRow:
    issue_id: str
    base: float
    multiplier: float
    analysis_late: bool
    analysis_fee: float
    total: float
    exempt: bool
    reason: str
    analysis_due: datetime
    repeat_suggested: bool


@dataclass
class TaskResult:
    task: Task
    submission: Submission | None
    status: str  # pending | overdue | done | violation


@dataclass
class TaskAdjustment:
    """Money impact of a founder-assigned task (custom or strategic) with KPI impact enabled."""
    title: str
    kind: str          # custom | strategic
    plus: float = 0.0  # added to bonus if done
    minus: float = 0.0  # subtracted from bonus if not done after the deadline
    status: str = ""    # done | missed | pending


@dataclass
class MonthCalculation:
    blocks: list[BlockResult]
    penalties_raw: float
    penalties_applied: float
    potential_penalties_applied: float
    bonus: float
    potential_bonus: float
    total: float
    potential_total: float
    gross: float
    potential_gross: float
    max_bonus: float
    score_pct: float
    potential_score_pct: float
    missing_metrics: list[str]
    overdue_count: int
    completed_count: int
    total_tasks: int
    provisional: bool
    period_ended: bool
    zeroed_blocks: dict[int, str]
    penalty_rows: list[PenaltyRow]
    task_results: list[TaskResult]
    task_adjustments: list[TaskAdjustment]
    warnings: list[str]
    evaluated_at: datetime
    has_kpi: bool = True                # False for fixed-salary departments (no scored blocks)
    needs_tasks: bool = True            # any active block is scored by task results
    variable_bonus: bool = False        # bonus is a % of a metric: no maximum, so no score %
    metric_values: dict[str, float | None] = field(default_factory=dict)  # entered + derived


# ── tasks ─────────────────────────────────────────────────────────────────────
_PLACEHOLDER = re.compile(r"\{nominal(?P<off>[+-]\d+)?(?P<gen>:gen)?\}")


def _render(text: str, nominal_month: str) -> str:
    """{nominal-1} -> 2026-10 ; {nominal-2:gen} -> 'сентября'."""
    def rep(m: re.Match) -> str:
        mo = shift_month(nominal_month, int(m["off"] or 0))
        return MONTHS_GEN[int(mo[5:]) - 1] if m["gen"] else mo
    return _PLACEHOLDER.sub(rep, text or "")


def generate_tasks(month: str, rules: Rules, start_date: str) -> list[Task]:
    """Tasks belong to the month of their actual (shifted) deadline."""
    check_month(month)
    start = parse_date(start_date)
    cal = rules.calendar()
    first, last = first_date(month), last_date(month)
    next_month = shift_month(month, 1)
    out: list[Task] = []

    def add(task_id: str, d: date, tpl, nominal: str) -> None:
        if month_of(d) != month or d < start:
            return
        hhmm = rules.resolve_time(tpl.time)
        detail = tpl.detail
        if tpl.detail_monday and tpl.schedule.type in ("daily", "daily_working") and d.weekday() == 0:
            detail = tpl.detail_monday
        out.append(Task(
            id=task_id, date=d, time=hhmm, deadline=at_local(d, hhmm, rules.timezone),
            title=_render(tpl.title, nominal), detail=_render(detail, nominal),
            block=tpl.block, kind=tpl.kind, checks=list(tpl.checks),
            zero_block_if_late=tpl.zero_block_if_late, zero_reason=tpl.zero_reason,
            also_counts=list(tpl.also_counts),
        ))

    for tpl in rules.tasks:
        s = tpl.schedule
        if s.type in ("daily", "daily_working"):   # "daily" = every calendar day, weekends and holidays included
            d = first
            while d <= last:
                if s.type == "daily" or cal.is_working(d):
                    add(f"daily:{d.isoformat()}:{tpl.key}", d, tpl, month)
                d += timedelta(days=1)
        elif s.type == "weekly":
            d, stop = first, first_date(next_month) + timedelta(days=6)
            while d <= stop:
                if d.weekday() == s.weekday:
                    actual = cal.previous_working(d) if s.shift == "previous_working" else d
                    add(f"weekly:{d.isoformat()}:{tpl.key}", actual, tpl, month_of(d))
                d += timedelta(days=1)
        elif s.type == "monthly_day":
            day = s.day if s.day is not None else rules.settings.get(s.day_setting or "")
            if day is None:
                continue
            for nm in (month, next_month):
                nominal = nominal_date(nm, int(day))
                actual = cal.previous_working(nominal) if s.shift == "previous_working" else nominal
                add(f"monthly:{nm}:{tpl.key}", actual, tpl, nm)
        elif s.type == "nth_working_day":
            for nm in (month, next_month):
                add(f"monthly:{nm}:{tpl.key}", cal.nth_working(nm, s.n), tpl, nm)

    out.sort(key=lambda t: (t.deadline, t.id))
    return out


def previous_working_date(d, rules: Rules) -> date:
    return rules.calendar().previous_working(parse_date(d))


def analysis_deadline(issue: Issue, rules: Rules) -> datetime:
    due = rules.calendar().add_working_days(parse_date(issue.date), rules.penalties.analysis_deadline_working_days)
    return end_of_local_date(due, rules.timezone)


# ── status & scoring ──────────────────────────────────────────────────────────
def _submitted(sub: Submission | None, now: datetime) -> Submission | None:
    return sub if sub is not None and sub.at <= now else None


def task_status(task: Task, sub: Submission | None, now) -> str:
    now = parse_ts(now)
    s = _submitted(sub, now)
    if s is None:
        return "overdue" if now > task.deadline else "pending"
    if not all(isinstance(s.checks.get(c.key), bool) for c in task.checks):
        return "violation" if now > task.deadline else "pending"
    if s.at > task.deadline or any(s.checks.get(c.key) is not True for c in task.checks):
        return "violation"
    return "done"


def _violation_coef(scoring: ViolationScoring, count: int) -> float:
    for tier in scoring.tiers:
        if count <= tier.max_violations:
            return tier.coef
    return scoring.else_coef


def _metric_coef(tiers: list[MetricTier], else_coef: float, value: float | None, events: int) -> float:
    for t in tiers:
        if t.min_value is not None and (value is None or value < t.min_value):
            continue
        if t.max_value is not None and (value is None or value > t.max_value):
            continue
        if t.max_events is not None and events > t.max_events:
            continue
        return t.coef
    return else_coef


def calculate_month(state: MonthState, now=None, history: list[Issue] | tuple = (),
                    adjustments: list[TaskAdjustment] | tuple = ()) -> MonthCalculation:
    rules, pen, tzname = state.rules, state.rules.penalties, state.rules.timezone
    now = parse_ts(now) if now is not None else utcnow()
    tasks = generate_tasks(state.month, rules, state.start_date)
    metric_defs = {m.key: m for m in rules.metrics}

    for key, mv in state.metrics.items():
        m = metric_defs.get(key)
        if m is None or m.ratio or mv.value is None:
            continue
        v = mv.value
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) \
                or v < m.min_value or v > m.max_value:
            raise ValueError(f"{m.label}: значение должно быть от {fmt_num(m.min_value)} "
                             f"до {fmt_num(m.max_value)} либо оставаться незаполненным")

    metric_values: dict[str, float | None] = {
        k: (state.metrics[k].value if k in state.metrics else None) for k, m in metric_defs.items() if not m.ratio}
    for k, m in metric_defs.items():
        if m.ratio:  # zero or unknown denominator -> not calculated (None), never an error
            num, den = metric_values.get(m.ratio.numerator), metric_values.get(m.ratio.denominator)
            metric_values[k] = num / den * m.ratio.multiplier if num is not None and den else None

    effective = state.closure.at if state.closure and state.closure.at <= now else now
    today = local_date(effective, tzname)
    start, month_last = parse_date(state.start_date), last_date(state.month)
    results = []
    late_ids: set[str] = set()
    for t in tasks:
        sub = state.submissions.get(t.id)
        status = task_status(t, sub, effective)
        # Accepted work is the only submission the score sees. Until the founder
        # answers, an already submitted task stays pending instead of becoming overdue.
        # A submission made after the deadline is still a violation while it awaits review.
        late_awaiting = False
        if sub is None and t.id in state.awaiting and status == "overdue":
            at = state.awaiting_at.get(t.id)
            late_awaiting = at is not None and at > t.deadline
            status = "violation" if late_awaiting else "pending"
        results.append(TaskResult(t, sub, status))
        if late_awaiting:
            late_ids.add(t.id)

    ids = [b.id for b in rules.blocks]
    violations = {i: set() for i in ids}
    violation_details: dict[int, dict[str, ViolationDetail]] = {i: {} for i in ids}
    pending = {i: set() for i in ids}
    eligible = {i: set() for i in ids}
    zeroed: dict[int, str] = {}

    for r in results:
        t = r.task
        s = _submitted(r.submission, effective)
        past = effective > t.deadline
        on_review = s is None and t.id in state.awaiting
        missed = not s and past and not on_review
        is_zero = bool(t.zero_block_if_late and ((s and s.at > t.deadline) or missed or t.id in late_ids))
        eligible[t.block].add(t.id)
        if r.status in ("overdue", "violation"):
            violations[t.block].add(t.id)
            if r.status == "overdue":
                detail = ViolationDetail(
                    kind="task", task_id=t.id, title=t.title, deadline=t.deadline,
                    reason="Не сдано в срок", zeroed=is_zero, source_block=t.block,
                )
            elif t.id in late_ids:
                detail = ViolationDetail(
                    kind="task", task_id=t.id, title=t.title, deadline=t.deadline,
                    submitted_at=state.awaiting_at.get(t.id),
                    reason="Сдано после срока (на проверке у фаундера)",
                    zeroed=is_zero, source_block=t.block, awaiting=True,
                )
            else:
                late = s is not None and s.at > t.deadline
                failed = [c.label for c in t.checks if s is not None and s.checks.get(c.key) is False]
                unmarked = [c.label for c in t.checks if s is not None and not isinstance(s.checks.get(c.key), bool)]
                if late and (failed or unmarked):
                    reason = "Сдано после срока; не пройдены пункты проверки"
                elif late:
                    reason = "Сдано после срока"
                elif failed and unmarked:
                    reason = "Не пройдены или не отмечены пункты проверки"
                elif unmarked:
                    reason = "Не отмечены пункты проверки"
                else:
                    reason = "Не пройдены пункты проверки"
                check_items = failed + [f"{lbl} (не отмечено)" for lbl in unmarked]
                detail = ViolationDetail(
                    kind="task", task_id=t.id, title=t.title, deadline=t.deadline,
                    submitted_at=s.at if s is not None else None,
                    reason=reason, failed_checks=check_items, zeroed=is_zero, source_block=t.block,
                )
            violation_details[t.block].setdefault(t.id, detail)
        if r.status == "pending":
            pending[t.block].add(t.id)
        if is_zero:
            zeroed.setdefault(t.block, t.zero_reason or f"Просрочена задача «{t.title}»: блок обнулён")
        for ac in t.also_counts:
            eligible[ac.block].add(t.id)
            val = s.checks.get(ac.check) if s else None
            if missed or val is False or (s and not isinstance(val, bool) and past):
                violations[ac.block].add(t.id)
                check_label = next((c.label for c in t.checks if c.key == ac.check), ac.check)
                if missed:
                    ac_reason = f"Не сдано в срок (пункт проверки: «{check_label}»)"
                    ac_checks: list[str] = []
                elif val is False:
                    ac_reason = "Не пройден пункт проверки"
                    ac_checks = [check_label]
                else:
                    ac_reason = "Не отмечен пункт проверки"
                    ac_checks = [f"{check_label} (не отмечено)"]
                violation_details[ac.block].setdefault(t.id, ViolationDetail(
                    kind="task", task_id=t.id, title=t.title, deadline=t.deadline,
                    submitted_at=s.at if s is not None else None,
                    reason=ac_reason, failed_checks=ac_checks,
                    also_counts=ac.block != t.block, source_block=t.block,
                ))
            elif not s or not isinstance(val, bool):
                pending[ac.block].add(t.id)

    unique = list({i.id: i for i in state.issues}.values())
    issues = [i for i in unique if not i.voided and month_of(parse_date(i.date)) == state.month
              and start <= parse_date(i.date) <= today]

    active = [b for b in rules.blocks if b.amount > 0 or isinstance(b.scoring, PercentOfMetricScoring)]
    needs_tasks = any(not isinstance(b.scoring, PercentOfMetricScoring) for b in active)
    variable_bonus = any(isinstance(b.scoring, PercentOfMetricScoring) for b in active)
    required = {b.scoring.metric for b in active if isinstance(b.scoring, (MetricScoring, PercentOfMetricScoring))}

    def is_missing(key: str) -> bool:
        mv, m = state.metrics.get(key), metric_defs[key]
        return mv is None or mv.value is None or (m.require_evidence and not (mv.evidence or "").strip())

    missing = [m.key for m in rules.metrics if m.key in required and is_missing(m.key)]
    period_ended = effective > end_of_local_date(month_last, tzname)
    has_eligible = start <= month_last

    warnings = list(rules.warnings)
    for tpl in rules.tasks:
        if tpl.schedule.day_setting and rules.settings.get(tpl.schedule.day_setting) is None:
            warnings.append(f"Срок задачи «{tpl.title}» не установлен: эта задача не включена в оценку.")
    if start > first_date(state.month) and has_eligible:
        warnings.append(f"Учёт начат {start.isoformat()}. Более ранние обязанности не оцениваются; "
                        f"автоматического пропорционального пересчёта бонуса нет.")
    if not has_eligible or (needs_tasks and not tasks):
        warnings.append("В периоде нет оцениваемых задач. Начисление автоматически не подтверждается.")

    blocks: list[BlockResult] = []
    for b in active:
        if isinstance(b.scoring, PercentOfMetricScoring):
            sc, m = b.scoring, metric_defs[b.scoring.metric]
            value = metric_values.get(sc.metric)
            miss = sc.metric in missing
            potential = value * sc.rate if value is not None and has_eligible else 0.0
            not_ready = miss or not period_ended
            reason = (f"Нужны значение «{m.label}» и основание" if miss
                      else f"{m.label}: {fmt_num(value)}{m.unit} × {fmt_num(sc.rate * 100)}%")
            blocks.append(BlockResult(b.id, b.name, 0.0, 0, 1.0, 0.0 if not_ready else potential,
                                      potential, 1 if not_ready else 0, reason))
        elif isinstance(b.scoring, MetricScoring):
            sc, m = b.scoring, metric_defs[b.scoring.metric]
            mv = state.metrics.get(sc.metric)
            event_issues = [i for i in issues if i.kind == sc.event_kind] if sc.event_kind else []
            events = len(event_issues)
            miss = sc.metric in missing
            c = _metric_coef(sc.missing_tiers if miss else sc.tiers, sc.else_coef, None if miss else mv.value, events)
            potential = b.amount * c if has_eligible and tasks else 0
            not_ready = miss or not period_ended
            kind_label = pen.kind_labels.get(sc.event_kind or "", sc.event_kind or "")
            reason = (f"Нужны значение «{m.label}» и основание" if miss
                      else f"{m.label}: {fmt_num(mv.value)}{m.unit}; {kind_label.lower()}: {events}")
            issue_details = [
                ViolationDetail(
                    kind="issue", issue_id=i.id, title=pen.kind_labels.get(i.kind, i.kind),
                    date=i.date, reason=i.description,
                )
                for i in event_issues
            ]
            blocks.append(BlockResult(b.id, b.name, b.amount, events, c, 0 if not_ready else potential,
                                      potential, 1 if not_ready else 0, reason, issue_details))
        else:
            count = len(violations[b.id])
            c = 0.0 if b.id in zeroed else _violation_coef(b.scoring, count)
            potential = b.amount * c if eligible[b.id] else 0
            earned = potential if not pending[b.id] and period_ended else 0
            reason = zeroed.get(b.id) or f"Нарушений: {count}; ожидается задач: {len(pending[b.id])}"
            blocks.append(BlockResult(b.id, b.name, b.amount, count, c, earned, potential, len(pending[b.id]),
                                      reason, list(violation_details[b.id].values())))

    rows: list[PenaltyRow] = []
    for i in issues:
        exempt = i.kind in pen.exempt_kinds or (pen.self_found_exempt and i.found_by_owner)
        due = analysis_deadline(i, rules)
        valid_analysis = bool(i.analysis.strip()) and i.analysis_at is not None and i.analysis_at <= effective
        late = (not exempt) and ((i.analysis_at > due) if valid_analysis else (effective > due))
        repeat_suggested = False
        base = 0 if exempt else pen.severity_amounts.get(i.severity, 0)
        mult = 1 if exempt else (pen.repeat_multiplier if i.repeat else 1)
        fee = pen.late_analysis_fee if late else 0
        if i.kind in pen.exempt_kinds:
            reason = f"{pen.kind_labels.get(i.kind, i.kind)} влияет на соответствующий блок, денежного штрафа нет"
        elif exempt:
            reason = "Ошибка найдена самим сотрудником: денежного штрафа нет"
        elif i.repeat:
            reason = "Подтверждённый повтор: основной штраф удвоен"
        else:
            reason = "Ошибка обнаружена другим сотрудником"
        rows.append(PenaltyRow(i.id, base, mult, late, fee, base * mult + fee, exempt, reason, due, repeat_suggested))

    cap = math.inf if rules.bonus_cap is None else rules.bonus_cap
    plus_earned = sum(a.plus for a in adjustments if a.status == "done")
    plus_potential = sum(a.plus for a in adjustments if a.status in ("done", "pending"))
    minus_earned = sum(a.minus for a in adjustments if a.status == "missed")
    gross = min(cap, sum(b.earned for b in blocks) + plus_earned)
    potential_gross = min(cap, sum(b.potential for b in blocks) + plus_potential)
    raw = sum(r.total for r in rows) + minus_earned
    applied, p_applied = min(gross, raw), min(potential_gross, raw)
    bonus, p_bonus = max(0.0, gross - applied), max(0.0, potential_gross - p_applied)
    max_bonus = 0.0 if variable_bonus else min(cap, sum(b.amount for b in active))
    provisional = (state.closure is None or not period_ended or bool(missing) or rules.draft
                   or (needs_tasks and not tasks) or any(b.pending > 0 for b in blocks)
                   or any(a.status == "pending" for a in adjustments))
    # Salary in another currency can't be added to the bonus: then total is the bonus only.
    fixed_part = 0.0 if rules.mixed_currency else rules.fixed

    return MonthCalculation(
        blocks=blocks, penalties_raw=raw, penalties_applied=applied, potential_penalties_applied=p_applied,
        bonus=bonus, potential_bonus=p_bonus, total=fixed_part + bonus, potential_total=fixed_part + p_bonus,
        gross=gross, potential_gross=potential_gross, max_bonus=max_bonus,
        score_pct=min(100.0, round(bonus / max_bonus * 100, 1)) if max_bonus else 0.0,
        potential_score_pct=min(100.0, round(p_bonus / max_bonus * 100, 1)) if max_bonus else 0.0,
        missing_metrics=missing,
        overdue_count=sum(1 for r in results if r.status == "overdue"),
        completed_count=sum(1 for r in results if r.status in ("done", "violation")),
        total_tasks=len(tasks), provisional=provisional, period_ended=period_ended, zeroed_blocks=zeroed,
        penalty_rows=rows, task_results=results, task_adjustments=list(adjustments),
        warnings=warnings, evaluated_at=effective,
        has_kpi=bool(active), needs_tasks=needs_tasks, variable_bonus=variable_bonus, metric_values=metric_values,
    )
