"""Compact, pre-calculated facts for LLM prompts. The LLM explains numbers; it never computes them."""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.engine import local_date, utcnow
from app.engine.schema import MetricScoring, PercentOfMetricScoring, Rules
from app.models import AuditLog, CustomTask, Department, MonthRecord, StrategicTask, WorkItem
from app.services.daily import today_view
from app.services.departments import department_rules
from app.services.months import rules_of, safe_calc
from app.services.visuals import is_final, score

STATUS_RU = {"pending": "ожидается", "overdue": "просрочено, не сдано", "done": "сдано", "violation": "нарушение"}
CUSTOM_STATUS_RU = {
    "todo": "к выполнению",
    "in_progress": "в работе",
    "submitted": "сдана (ожидает проверки фаундера)",
    "accepted": "принята",
    "declined": "возвращена на доработку",
}
STRATEGIC_STATUS_RU = {"todo": "к выполнению", "in_progress": "в работе", "done": "выполнена"}
WORK_STATUS_RU = {"todo": "новая", "in_progress": "в работе", "done": "выполнена"}
SCOPE_RU = {"rules_month": "правила месяца", "rules_template": "шаблон для новых месяцев",
            "rules_confirm": "подтверждение правил"}


def _t(s: str | None, n: int = 300) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n] + "…"


def _metric_tiers(sc: MetricScoring) -> str:
    parts = []
    for t in sc.tiers:
        cond = []
        if t.min_value is not None:
            cond.append(f"≥{t.min_value:g}")
        if t.max_value is not None:
            cond.append(f"≤{t.max_value:g}")
        if t.max_events is not None:
            cond.append(f"событий «{sc.event_kind}» ≤{t.max_events}")
        parts.append(" и ".join(cond) + f" → {t.coef * 100:g}%")
    return f"показатель {sc.metric}: " + "; ".join(parts) + f"; иначе {sc.else_coef * 100:g}%"


def rules_summary(rules: Rules) -> dict:
    blocks = []
    for b in rules.blocks:
        sc = b.scoring
        if b.amount <= 0 and not isinstance(sc, PercentOfMetricScoring):
            continue
        if isinstance(sc, PercentOfMetricScoring):
            scoring = f"бонус = {sc.rate * 100:g}% от показателя «{sc.metric}» (без потолка, если максимум не задан)"
        elif isinstance(sc, MetricScoring):
            scoring = _metric_tiers(sc)
        else:
            scoring = "; ".join(f"≤{t.max_violations} нарушений → {t.coef * 100:g}%" for t in sc.tiers) + \
                      f"; больше → {sc.else_coef * 100:g}%"
        blocks.append({"id": b.id, "name": b.name, "max": b.amount, "description": b.description, "scoring": scoring})
    p = rules.penalties
    metrics = [{"key": m.key, "label": m.label, "unit": m.unit, "target": m.target, "direction": m.direction,
                "weight": m.weight, "derived": bool(m.ratio)} for m in rules.metrics]
    return {"title": rules.title, "draft": rules.draft, "currency": rules.currency, "fixed": rules.fixed,
            "fixed_currency": rules.fixed_cur, "bonus_cap": rules.bonus_cap, "blocks": blocks, "metrics": metrics,
            "penalties": {"by_severity": p.severity_amounts, "repeat_multiplier": p.repeat_multiplier,
                          "analysis_deadline_working_days": p.analysis_deadline_working_days,
                          "late_analysis_fee": p.late_analysis_fee}}


def month_facts(db: Session, rec: MonthRecord, detailed: bool) -> dict:
    out: dict = {"month": rec.month, "closed": bool(rec.closure_json)}
    calc, err = safe_calc(db, rec)
    if err:
        out["error"] = err
        return out
    rules, final = rules_of(rec), is_final(calc)
    out.update(status="итог" if final else "прогноз", score_pct=None if calc.variable_bonus else score(calc),
               metric_values=calc.metric_values,
               kpi=calc.bonus if final else calc.potential_bonus, kpi_max=calc.max_bonus,
               total_with_fixed=calc.total if final else calc.potential_total, penalties=calc.penalties_raw,
               tasks_total=calc.total_tasks, tasks_submitted=calc.completed_count, tasks_overdue=calc.overdue_count)
    if not detailed:
        out["blocks"] = [{"name": b.name, "coef_pct": b.coefficient * 100, "violations": b.violations}
                         for b in calc.blocks]
        return out
    out["blocks"] = [{"id": b.id, "name": b.name, "max": b.max, "coef_pct": b.coefficient * 100,
                      "violations": b.violations, "forecast": b.potential, "earned": b.earned,
                      "tasks_pending": b.pending, "note": b.reason} for b in calc.blocks]
    out["metrics"] = rec.metrics_json or {}
    viol = []
    for r in calc.task_results:
        if r.status not in ("violation", "overdue"):
            continue
        item = {"date": r.task.date.isoformat(), "block": r.task.block, "task": r.task.title,
                "status": STATUS_RU[r.status]}
        s = r.submission
        if s:
            item["late"] = s.at > r.task.deadline
            failed = [c.label for c in r.task.checks if s.checks.get(c.key) is not True]
            if failed:
                item["failed_checks"] = failed
            if s.comment:
                item["comment"] = _t(s.comment)
        viol.append(item)
    out["violations_total"] = len(viol)
    out["violations"] = viol[-40:]
    pen = {p.issue_id: p for p in calc.penalty_rows}
    labels = rules.penalties.kind_labels
    out["issues"] = [{"date": i.date, "kind": labels.get(i.kind, i.kind), "severity": i.severity,
                      "category": i.category, "description": _t(i.description), "repeat": i.repeat,
                      "voided": i.voided, "penalty": pen[i.id].total if i.id in pen else 0,
                      "analysis": _t(i.analysis) or None,
                      "analysis_late": pen[i.id].analysis_late if i.id in pen else False}
                     for i in rec.issues][-30:]
    out["warnings"] = calc.warnings
    if rec.closure_json:
        out["closure_note"] = _t(rec.closure_json.get("note"))
    return out


def department_facts(db: Session, dept: Department, months: int = 6, detailed: int = 3) -> dict:
    recs = list(db.scalars(select(MonthRecord).where(MonthRecord.department_id == dept.id)
                           .order_by(MonthRecord.month.desc()).limit(months)))
    rules = rules_of(recs[0]) if recs else department_rules(dept)
    changes = db.scalars(select(AuditLog).where(AuditLog.department_id == dept.id,
                                                AuditLog.action.in_(tuple(SCOPE_RU)))
                         .order_by(AuditLog.at.desc()).limit(10))

    # All active and recent custom tasks assigned by the founder
    custom_tasks_raw = list(db.scalars(
        select(CustomTask).where(CustomTask.department_id == dept.id)
        .order_by(CustomTask.due_date.desc(), CustomTask.due_time.desc())
    ))
    custom_tasks = [{
        "id": t.id,
        "title": t.title,
        "detail": _t(t.detail),
        "due_date": t.due_date,
        "due_time": t.due_time,
        "status": CUSTOM_STATUS_RU.get(t.status, t.status),
        "kpi_impact": t.kpi_impact,
        "bonus_amount": t.bonus_amount if t.kpi_impact else 0,
        "penalty_amount": t.penalty_amount if t.kpi_impact else 0,
        "review_comment": _t(t.review_comment) if t.review_comment else None,
        "employee_comment": _t(t.employee_comment) if t.employee_comment else None,
    } for t in custom_tasks_raw]

    # Strategic tasks
    strategic_tasks_raw = list(db.scalars(
        select(StrategicTask).where(StrategicTask.department_id == dept.id)
        .order_by(StrategicTask.created_at.desc())
    ))
    strategic_tasks = [{
        "title": s.title,
        "detail": _t(s.detail),
        "status": STRATEGIC_STATUS_RU.get(s.status, s.status),
        "deadline": s.deadline,
        "kpi_impact": s.kpi_impact,
    } for s in strategic_tasks_raw]

    # Self-logged work items
    work_items_raw = list(db.scalars(
        select(WorkItem).where(WorkItem.department_id == dept.id)
        .order_by(WorkItem.created_at.desc())
    ))
    work_items = [{
        "title": w.title,
        "detail": _t(w.detail),
        "status": WORK_STATUS_RU.get(w.status, w.status),
        "deadline": w.deadline,
        "assigned_by_founder": w.assigned,
    } for w in work_items_raw]

    # Tasks currently on review or due for today
    today_tasks = []
    if recs:
        rec_now = recs[0]
        calc, err = safe_calc(db, rec_now)
        if not err and calc:
            tv = today_view(db, dept, rec_now, calc, rules)
            for item in tv.get("items", []):
                today_tasks.append({
                    "kind": "разовая задача фаундера" if item.get("kind") == "custom" else "регулярная задача",
                    "title": item.get("title"),
                    "status": {"awaiting": "сдана, на проверке", "overdue": "просрочена", "pending": "ожидается сдача", "done": "выполнена"}.get(item.get("status"), item.get("status")),
                    "time": item.get("time"),
                    "detail": _t(item.get("detail", "")),
                    "deadline": str(item.get("deadline", "")),
                })

    return {
        "department": dept.name,
        "kpi_holder": dept.kpi_holder,
        "rules": rules_summary(rules),
        "today_tasks": today_tasks,
        "custom_tasks": custom_tasks,
        "strategic_tasks": strategic_tasks,
        "work_items": work_items,
        "months": [month_facts(db, r, i < detailed) for i, r in enumerate(recs)],
        "rule_changes": [{
            "date": a.at[:10],
            "by": a.actor_name,
            "scope": SCOPE_RU[a.action],
            "month": a.month,
            "reason": _t(a.reason),
            "changes": (a.details or {}).get("changes", [])
        } for a in changes],
    }


def build_context(db: Session, depts: list[Department]) -> str:
    data = {"today": local_date(utcnow(), "Europe/Moscow").isoformat(),
            "departments": [department_facts(db, d) for d in depts]}
    return json.dumps(data, ensure_ascii=False, default=str)
