"""Statistics and view-model builders for structured department requests (`FarmRequest`)."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.engine.calendar import last_date, local_date, tz, utcnow
from app.models import FarmAdAccount, FarmRequest, FarmRequestTgUser, FarmSocialAccount
from app.services import ecards_sync, nocodb_sync
from app.services.farm_requests_fields import (
    AD_ACCOUNT_STATUS_OPTIONS,
    CONSUMABLE_TYPES,
    PRIORITIES,
    REQUEST_KIND_OPTIONS,
    SASHA_ISSUE_KINDS,
    STATUS_ORDER,
    ad_account_status_label,
    bm_display,
    consumable_label,
    format_cost,
    format_cost_input,
    parse_ad_account_cards,
    priority_label,
    request_kind_label,
    soc_display,
    status_label,
)
from app.services.request_stats import (
    _avg,
    _build_column_chart,
    _median,
    _parse_period_bounds,
    build_time_buckets,
    month_bounds_ts,
)

_OPEN_STATUSES = ("new", "in_progress")


def _resolution_seconds(req: FarmRequest) -> float | None:
    if req.status != "done" or req.resolved_at is None:
        return None
    return max(0.0, req.resolved_at - req.created_at)


def _take_seconds(req: FarmRequest) -> float | None:
    if req.taken_at is None:
        return None
    return max(0.0, req.taken_at - req.created_at)


def _work_seconds(req: FarmRequest) -> float | None:
    if req.status != "done" or req.resolved_at is None or req.taken_at is None:
        return None
    return max(0.0, req.resolved_at - req.taken_at)


def _fmt_ts(ts: float | None, zone: Any, *, with_year: bool = False) -> str:
    if not ts:
        return "—"
    fmt = "%d.%m.%Y %H:%M" if with_year else "%d.%m %H:%M"
    return datetime.fromtimestamp(float(ts), tz=zone).strftime(fmt)


def _fmt_date(ts: float | None, zone: Any) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(float(ts), tz=zone).strftime("%d.%m.%Y")


def _fmt_time(ts: float | None, zone: Any) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts), tz=zone).strftime("%H:%M")


def _known_requesters(db: Session, queue_key: str, *, limit: int = 80) -> list[dict[str, str]]:
    """Return known Telegram requesters (with saved tag) enriched with latest display name."""
    users = list(
        db.scalars(
            select(FarmRequestTgUser)
            .where(FarmRequestTgUser.tag != "")
            .order_by(FarmRequestTgUser.updated_at.desc())
        )
    )
    meta_by_id: dict[str, tuple[str, str]] = {}
    recent_reqs = list(
        db.scalars(
            select(FarmRequest)
            .where(FarmRequest.queue_key == queue_key)
            .order_by(FarmRequest.created_at.desc(), FarmRequest.id.desc())
            .limit(400)
        )
    )
    for req in recent_reqs:
        uid = str(req.requester_tg_id or "").strip()
        if uid and uid not in meta_by_id:
            meta_by_id[uid] = (
                str(req.requester_name or "").strip(),
                str(req.requester_tg_chat_id or uid).strip(),
            )
    op_ids = set(_configured_operator_names().keys())
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for u in users:
        uid = str(u.tg_user_id or "").strip()
        tag = str(u.tag or "").strip()
        if not uid or not tag or uid in op_ids or uid in seen:
            continue
        seen.add(uid)
        req_name, chat_id = meta_by_id.get(uid, ("", uid))
        out.append({
            "tg_user_id": uid,
            "chat_id": chat_id or uid,
            "tag": tag,
            "name": req_name or tag,
        })
    out.sort(key=lambda x: (x["tag"].lower(), x["name"].lower()))
    return out[:limit]


def _social_account_options(db: Session, *, limit: int = 150) -> list[dict[str, Any]]:
    rows = list(
        db.scalars(
            select(FarmSocialAccount)
            .where(FarmSocialAccount.active.is_(True))
            .order_by(FarmSocialAccount.updated_at.desc(), FarmSocialAccount.id.desc())
            .limit(limit)
        )
    )
    return [
        {
            "id": s.id,
            "name": s.name,
            "bm_id": s.bm_id or "",
            "owner_tag": s.owner_tag or "",
            "owner_tg_id": s.owner_tg_id or "",
        }
        for s in rows
    ]


def _configured_operator_names() -> dict[str, str]:
    out: dict[str, str] = {}
    if (settings.FARM_OPERATOR_EGOR_TG_ID or "").strip():
        out[settings.FARM_OPERATOR_EGOR_TG_ID.strip()] = (settings.FARM_OPERATOR_EGOR_NAME or "Егор").strip()
    if (settings.FARM_OPERATOR_SASHA_TG_ID or "").strip():
        out[settings.FARM_OPERATOR_SASHA_TG_ID.strip()] = (settings.FARM_OPERATOR_SASHA_NAME or "Саша").strip()
    return out


def _operator_options(db: Session, queue_key: str) -> list[tuple[str, str]]:
    names = _configured_operator_names()
    rows = db.execute(
        select(FarmRequest.operator_tg_id, FarmRequest.operator_name)
        .where(FarmRequest.queue_key == queue_key, FarmRequest.operator_tg_id.is_not(None))
        .distinct()
    ).all()
    for op_id, op_name in rows:
        uid = str(op_id or "").strip()
        if not uid:
            continue
        if uid not in names:
            names[uid] = (op_name or uid).strip()
        elif not names[uid] and op_name:
            names[uid] = op_name.strip()
    return sorted(names.items(), key=lambda x: x[1].lower())


def _acct_chip(acct: FarmAdAccount, *, personal_view: bool = False) -> dict[str, Any]:
    cur = acct.spend_currency or settings.FARM_REQUESTS_COST_CURRENCY
    card_cur = acct.card_spend_currency or cur
    chip: dict[str, Any] = {
        "account_id": acct.account_id,
        "card_number": acct.card_number or "",
        "card_spend": acct.card_spend,
        "card_spend_label": format_cost(acct.card_spend, card_cur) if acct.card_spend is not None else "",
        "status": acct.status,
        "status_label": ad_account_status_label(acct.status),
        "nocodb_raw_status": "" if personal_view else (acct.nocodb_raw_status or ""),
        "spend": acct.spend,
        "spend_label": format_cost(acct.spend, cur) if acct.spend is not None else "",
        "social_name": acct.social_name or "",
        "bm_id": acct.bm_id or "",
    }
    if not personal_view:
        chip["farm_spend"] = acct.farm_spend
        chip["farm_spend_label"] = format_cost(acct.farm_spend, cur) if acct.farm_spend is not None else ""
        chip["nocodb_sync_status"] = acct.nocodb_sync_status or "skipped"
    return chip


def _row_view(
    req: FarmRequest,
    zone: Any,
    *,
    now_ts: float,
    currency: str,
    accounts_by_req: dict[int, list[FarmAdAccount]] | None = None,
    personal_view: bool = False,
) -> dict[str, Any]:
    c_data = req.creation_data_json or {}
    d_data = req.completion_data_json or {}
    kind = (req.request_kind or c_data.get("request_kind") or "").strip() or "standard"
    linked = (accounts_by_req or {}).get(req.id, [])
    return {
        "id": req.id,
        "status": req.status,
        "status_label": status_label(req.status),
        "request_kind": kind,
        "request_kind_label": request_kind_label(kind),
        "priority": req.priority,
        "priority_label": priority_label(req.priority),
        "is_urgent": req.priority == "urgent",
        "created_label": _fmt_ts(req.created_at, zone),
        "created_full_label": _fmt_ts(req.created_at, zone, with_year=True),
        "created_date_label": _fmt_date(req.created_at, zone),
        "created_time_label": _fmt_time(req.created_at, zone),
        "taken_label": _fmt_ts(req.taken_at, zone),
        "resolved_label": _fmt_ts(req.resolved_at, zone),
        "age_seconds": max(0.0, now_ts - req.created_at),
        "requester_name": req.requester_name or req.requester_tg_id,
        "operator_tg_id": "" if personal_view else (req.operator_tg_id or ""),
        "operator_name": "" if personal_view else (req.operator_name or (c_data.get("assigned_operator_name") or "—")),
        "created_by_operator": bool(c_data.get("created_by_operator")),
        "created_by_operator_name": "" if personal_view else str(c_data.get("created_by_operator_name") or "").strip(),
        "tag": req.tag or str(c_data.get("tag") or "—"),
        "soc_display": soc_display(c_data),
        "needs_new_soc": bool(req.needs_new_soc or c_data.get("needs_new_soc")),
        "bm_display": bm_display(c_data),
        "bm_id": str(d_data.get("bm_id") or c_data.get("bm_id") or "").strip(),
        "needs_new_bm": bool(c_data.get("needs_new_bm")),
        "assigned_operator_name": "" if personal_view else (c_data.get("assigned_operator_name") or req.operator_name or "").strip(),
        "consumable_type": req.consumable_type,
        "consumable_label": consumable_label(req.consumable_type),
        "ad_accounts_count": req.ad_accounts_count or 0,
        "tz_currency": (c_data.get("tz_currency") or "").strip(),
        "soc_name": (d_data.get("soc_name") or d_data.get("soc_names_text") or "").strip(),
        "ad_account_ids": (d_data.get("ad_account_ids") or "").strip(),
        "ad_account_cards": parse_ad_account_cards(d_data.get("ad_account_cards")),
        "fan_page_ids": (
            str(d_data.get("fan_page_ids_text") or "").strip()
            or ", ".join(str(x) for x in (d_data.get("fan_page_ids") or []) if str(x).strip())
        ),
        "bm_ids": (d_data.get("bm_ids_text") or d_data.get("bm_id") or c_data.get("bm_id") or "").strip(),
        "result": str(d_data.get("result") or "").strip(),
        "ad_accounts": [_acct_chip(a, personal_view=personal_view) for a in linked],
        "cost": req.cost,
        "cost_label": format_cost(req.cost, currency),
        "cost_input": format_cost_input(req.cost),
        "cancel_reason": (req.cancel_reason or "").strip(),
        "take_seconds": _take_seconds(req),
        "work_seconds": _work_seconds(req),
        "resolution_seconds": _resolution_seconds(req),
    }


def _apply_filters(
    stmt,
    *,
    status: str,
    consumable_type: str,
    priority: str,
    tag: str,
    operator: str,
    request_kind: str,
):
    if status:
        stmt = stmt.where(FarmRequest.status == status)
    if consumable_type:
        stmt = stmt.where(FarmRequest.consumable_type == consumable_type)
    if priority:
        stmt = stmt.where(FarmRequest.priority == priority)
    if tag:
        stmt = stmt.where(FarmRequest.tag == tag)
    if operator:
        stmt = stmt.where(FarmRequest.operator_tg_id == operator)
    if request_kind:
        if request_kind == "standard":
            stmt = stmt.where(or_(FarmRequest.request_kind == "", FarmRequest.request_kind == "standard"))
        else:
            stmt = stmt.where(FarmRequest.request_kind == request_kind)
    return stmt


def month_farm_requests_summary(db: Session, queue_key: str, month: str) -> dict[str, Any]:
    """Compact monthly summary for `/dashboard` department card."""
    start_ts, end_ts = month_bounds_ts(month)
    created_rows = list(
        db.scalars(
            select(FarmRequest).where(
                FarmRequest.queue_key == queue_key,
                FarmRequest.created_at >= start_ts,
                FarmRequest.created_at < end_ts,
            )
        )
    )
    done_rows = list(
        db.scalars(
            select(FarmRequest).where(
                FarmRequest.queue_key == queue_key,
                FarmRequest.status == "done",
                FarmRequest.resolved_at.is_not(None),
                FarmRequest.resolved_at >= start_ts,
                FarmRequest.resolved_at < end_ts,
            )
        )
    )
    open_count = len(list(
        db.scalars(
            select(FarmRequest.id).where(
                FarmRequest.queue_key == queue_key,
                FarmRequest.status.in_(_OPEN_STATUSES),
            )
        )
    ))
    durs = [d for r in done_rows if (d := _resolution_seconds(r)) is not None]
    total_cost = sum(float(r.cost or 0.0) for r in done_rows)
    total_accounts = sum(int(r.ad_accounts_count or 0) for r in done_rows)
    return {
        "month": month,
        "created_count": len(created_rows),
        "done_count": len(done_rows),
        "open_count": open_count,
        "total_accounts": total_accounts,
        "total_cost": round(total_cost, 2),
        "total_cost_label": format_cost(total_cost, settings.FARM_REQUESTS_COST_CURRENCY) if done_rows else "—",
        "median_resolution_seconds": _median(durs),
    }


def _build_ad_accounts_view(
    db: Session,
    *,
    zone: Any,
    currency: str,
    operator: str,
    tag: str,
    acct_q: str,
    requester_tg_id: str | None = None,
    personal_view: bool = False,
) -> dict[str, Any]:
    stmt = select(FarmAdAccount)
    if requester_tg_id:
        stmt = stmt.where(FarmAdAccount.requester_tg_id == requester_tg_id)
    if operator and not requester_tg_id:
        stmt = stmt.where(FarmAdAccount.operator_tg_id == operator)
    if tag and not requester_tg_id:
        stmt = stmt.where(FarmAdAccount.requester_tag == tag)
    clean_q = (acct_q or "").strip()
    if clean_q:
        like = f"%{clean_q.lower()}%"
        search_cols = [
            func.lower(FarmAdAccount.account_id).like(like),
            func.lower(FarmAdAccount.card_number).like(like),
            func.lower(FarmAdAccount.social_name).like(like),
            func.lower(FarmAdAccount.bm_id).like(like),
        ]
        if not requester_tg_id:
            search_cols.extend([
                func.lower(FarmAdAccount.requester_tag).like(like),
                func.lower(FarmAdAccount.requester_name).like(like),
                func.lower(FarmAdAccount.operator_name).like(like),
            ])
        stmt = stmt.where(or_(*search_cols))
    rows = list(db.scalars(stmt.order_by(FarmAdAccount.issued_at.desc(), FarmAdAccount.id.desc()).limit(200)))

    total_spend_vals = [float(r.spend) for r in rows if r.spend is not None]
    farm_spend_vals = [] if personal_view else [float(r.farm_spend) for r in rows if r.farm_spend is not None]
    # Deduplicate by card_number so a card shared across multiple ad accounts is counted once.
    card_spend_by_number: dict[str, float] = {}
    for r in rows:
        if r.card_spend is None:
            continue
        card_key = (r.card_number or "").strip() or f"_acct:{r.id}"
        if card_key not in card_spend_by_number:
            card_spend_by_number[card_key] = float(r.card_spend)
    active_count = sum(1 for r in rows if r.status == "active")
    banned_count = sum(1 for r in rows if r.status == "banned")
    unban_count = sum(1 for r in rows if r.status == "unban_requested")
    pending_sync_count = 0 if personal_view else sum(1 for r in rows if r.nocodb_sync_status == "pending")
    failed_sync_count = 0 if personal_view else sum(1 for r in rows if r.nocodb_sync_status == "failed")

    items = []
    for a in rows[:100]:
        cur = a.spend_currency or currency
        card_cur = a.card_spend_currency or cur
        item: dict[str, Any] = {
            "id": a.id,
            "account_id": a.account_id,
            "card_number": a.card_number or "",
            "card_spend": a.card_spend,
            "card_spend_label": format_cost(a.card_spend, card_cur) if a.card_spend is not None else "—",
            "card_spend_synced_label": _fmt_ts(a.card_spend_synced_at, zone),
            "request_id": a.request_id,
            "social_name": a.social_name or "—",
            "bm_id": a.bm_id or "—",
            "status": a.status,
            "status_label": ad_account_status_label(a.status),
            "spend": a.spend,
            "spend_label": format_cost(a.spend, cur) if a.spend is not None else "—",
            "issued_label": _fmt_ts(a.issued_at, zone, with_year=True),
            "issued_date_label": _fmt_date(a.issued_at, zone),
            "issued_time_label": _fmt_time(a.issued_at, zone),
        }
        if not personal_view:
            status_synced = bool((a.nocodb_raw_status or "").strip() or a.spend_synced_at)
            raw_st = (a.nocodb_raw_status or "").strip()
            item.update({
                "requester_name": a.requester_name or a.requester_tg_id or "—",
                "requester_tag": a.requester_tag or "—",
                "operator_name": a.operator_name or "—",
                "nocodb_raw_status": raw_st,
                "status_synced": status_synced,
                "status_source_title": (
                    f"Из NocoDB: {raw_st}" if raw_st
                    else ("Синхронизировано с NocoDB" if a.spend_synced_at else "Значение по умолчанию (не синхронизировано с NocoDB)")
                ),
                "farm_spend": a.farm_spend,
                "farm_spend_label": format_cost(a.farm_spend, cur) if a.farm_spend is not None else "—",
                "synced_label": _fmt_ts(a.spend_synced_at, zone),
                "nocodb_sync_status": a.nocodb_sync_status or "skipped",
                "nocodb_sync_error": a.nocodb_sync_error or "",
            })
        items.append(item)

    total_spend = round(sum(total_spend_vals), 2) if total_spend_vals else None
    total_farm_spend = round(sum(farm_spend_vals), 2) if farm_spend_vals else None
    total_card_spend = round(sum(card_spend_by_number.values()), 2) if card_spend_by_number else None
    result: dict[str, Any] = {
        "total": len(rows),
        "active_count": active_count,
        "banned_count": banned_count,
        "unban_count": unban_count,
        "total_spend": total_spend,
        "total_spend_label": format_cost(total_spend, currency) if total_spend is not None else "—",
        "total_card_spend": total_card_spend,
        "total_card_spend_label": format_cost(total_card_spend, currency) if total_card_spend is not None else "—",
        "rows": items,
    }
    if not personal_view:
        result.update({
            "pending_sync_count": pending_sync_count,
            "failed_sync_count": failed_sync_count,
            "total_farm_spend": total_farm_spend,
            "total_farm_spend_label": format_cost(total_farm_spend, currency) if total_farm_spend is not None else "—",
            "nocodb_enabled": nocodb_sync.enabled(),
            "nocodb_push_enabled": nocodb_sync.push_enabled(),
            "ecards_enabled": ecards_sync.enabled(),
        })
    return result


def build_farm_requests_view(
    db: Session,
    *,
    queue_key: str,
    period: str = "month",
    ref_date: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    status: str = "",
    consumable_type: str = "",
    priority: str = "",
    tag: str = "",
    operator: str = "",
    request_kind: str = "",
    acct_q: str = "",
    month_hint: str | None = None,
    requester_tg_id: str | None = None,
    personal_view: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build complete filterable view-model for `_sec_farm_requests.html`."""
    current = now or utcnow()
    zone = tz(settings.TIMEZONE)
    today = local_date(current, settings.TIMEZONE)
    week_from = today - timedelta(days=today.weekday())
    week_to = week_from + timedelta(days=6)
    month_from = today.replace(day=1)
    month_to = last_date(today.strftime("%Y-%m"))
    days90_from = today - timedelta(days=89)
    days90_to = today
    currency = settings.FARM_REQUESTS_COST_CURRENCY

    bounds = _parse_period_bounds(
        period, ref_date, month_hint, current, date_from=date_from, date_to=date_to,
    )
    start_day = bounds["start_day"]
    end_day = bounds["end_day"]
    start_ts = datetime(start_day.year, start_day.month, start_day.day, tzinfo=zone).timestamp()
    end_ts = datetime(end_day.year, end_day.month, end_day.day, tzinfo=zone).timestamp()
    bucket_unit = bounds["bucket_unit"]

    scoped_requester = (requester_tg_id or "").strip() or None
    sel_status = (status or "").strip()
    sel_cons = (consumable_type or "").strip()
    sel_prio = (priority or "").strip()
    sel_tag = "" if scoped_requester else (tag or "").strip()
    sel_op = "" if scoped_requester else (operator or "").strip()
    sel_kind = (request_kind or "").strip()
    sel_acct_q = (acct_q or "").strip()

    all_tags = [] if scoped_requester else sorted(
        {t for t in db.scalars(select(FarmRequest.tag).where(FarmRequest.queue_key == queue_key).distinct()) if t},
        key=str.lower,
    )
    operator_options = [] if scoped_requester else _operator_options(db, queue_key)

    filter_kwargs = dict(
        status=sel_status,
        consumable_type=sel_cons,
        priority=sel_prio,
        tag=sel_tag,
        operator=sel_op,
        request_kind=sel_kind,
    )

    def _scope(stmt):
        if scoped_requester:
            return stmt.where(FarmRequest.requester_tg_id == scoped_requester)
        return stmt

    created_stmt = _apply_filters(
        _scope(select(FarmRequest).where(
            FarmRequest.queue_key == queue_key,
            FarmRequest.created_at >= start_ts,
            FarmRequest.created_at < end_ts,
        )),
        **filter_kwargs,
    )
    done_stmt = _apply_filters(
        _scope(select(FarmRequest).where(
            FarmRequest.queue_key == queue_key,
            FarmRequest.status == "done",
            FarmRequest.resolved_at.is_not(None),
            FarmRequest.resolved_at >= start_ts,
            FarmRequest.resolved_at < end_ts,
        )),
        **filter_kwargs,
    )
    open_stmt = _apply_filters(
        _scope(select(FarmRequest).where(
            FarmRequest.queue_key == queue_key,
            FarmRequest.status.in_(_OPEN_STATUSES),
        )),
        **filter_kwargs,
    ).order_by(
        # Urgent requests first, then oldest first
        (FarmRequest.priority != "urgent").asc(),
        FarmRequest.created_at.asc(),
    )
    recent_stmt = _apply_filters(
        _scope(select(FarmRequest).where(
            FarmRequest.queue_key == queue_key,
            (
                ((FarmRequest.created_at >= start_ts) & (FarmRequest.created_at < end_ts))
                | (
                    FarmRequest.resolved_at.is_not(None)
                    & (FarmRequest.resolved_at >= start_ts)
                    & (FarmRequest.resolved_at < end_ts)
                )
            ),
        )),
        **filter_kwargs,
    ).order_by(FarmRequest.created_at.desc()).limit(50)

    created_rows = list(db.scalars(created_stmt))
    done_rows = list(db.scalars(done_stmt))
    open_rows = list(db.scalars(open_stmt))
    recent_rows = list(db.scalars(recent_stmt))

    resolution_durs = [d for r in done_rows if (d := _resolution_seconds(r)) is not None]
    take_durs = [d for r in created_rows if (d := _take_seconds(r)) is not None]
    total_accounts = sum(int(r.ad_accounts_count or 0) for r in done_rows)
    total_cost = round(sum(float(r.cost or 0.0) for r in done_rows), 2)
    avg_cost_per_account = round(total_cost / total_accounts, 2) if (done_rows and total_accounts > 0) else None
    urgent_open_count = sum(1 for r in open_rows if r.priority == "urgent")

    stats = {
        "created_count": len(created_rows),
        "done_count": len(done_rows),
        "open_count": len(open_rows),
        "urgent_open_count": urgent_open_count,
        "total_accounts": total_accounts,
        "total_cost": total_cost,
        "total_cost_label": format_cost(total_cost, currency) if done_rows and total_cost else "—",
        "avg_cost_per_account": avg_cost_per_account,
        "avg_cost_per_account_label": format_cost(avg_cost_per_account, currency),
        "avg_resolution_seconds": _avg(resolution_durs),
        "median_resolution_seconds": _median(resolution_durs),
        "median_take_seconds": _median(take_durs),
    }

    bucket_defs, bucket_key = build_time_buckets(start_day, end_day, bucket_unit, zone)
    created_by_bucket: dict[Any, int] = defaultdict(int)
    done_count_by_bucket: dict[Any, int] = defaultdict(int)
    done_durs_by_bucket: dict[Any, list[float]] = defaultdict(list)

    for r in created_rows:
        created_by_bucket[bucket_key(r.created_at)] += 1
    for r in done_rows:
        if r.resolved_at is not None:
            bk = bucket_key(r.resolved_at)
            done_count_by_bucket[bk] += 1
            dur = _resolution_seconds(r)
            if dur is not None:
                done_durs_by_bucket[bk].append(dur)

    buckets = [
        {
            "key": str(key),
            "label": label,
            "full_label": full_label,
            "created_count": created_by_bucket.get(key, 0),
            "done_count": done_count_by_bucket.get(key, 0),
            "median_resolution_seconds": _median(done_durs_by_bucket.get(key, [])),
        }
        for key, label, full_label in bucket_defs
    ]
    volume_chart = _build_column_chart(buckets, "created_count", kind="count")
    volume_chart["start_marker"] = None
    speed_chart = _build_column_chart(buckets, "median_resolution_seconds", kind="duration")

    # Breakdowns
    cons_data: dict[str, dict[str, Any]] = defaultdict(lambda: {"count": 0, "accounts": 0, "cost": 0.0})
    prio_data: dict[str, dict[str, Any]] = defaultdict(lambda: {"count": 0, "accounts": 0, "cost": 0.0})
    tag_data: dict[str, dict[str, Any]] = defaultdict(lambda: {"count": 0, "accounts": 0, "cost": 0.0})
    status_counts: dict[str, int] = defaultdict(int)
    op_names_map = dict(operator_options)
    op_stats: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "name": "",
        "created_count": 0,
        "done_count": 0,
        "open_count": 0,
        "accounts": 0,
        "cost": 0.0,
        "take_durs": [],
        "work_durs": [],
        "res_durs": [],
    })

    def _op_bucket(req: FarmRequest) -> dict[str, Any]:
        c_data = req.creation_data_json or {}
        op_id = str(req.operator_tg_id or c_data.get("assigned_operator_tg_id") or "").strip() or "_unassigned"
        slot = op_stats[op_id]
        if not slot["name"]:
            if op_id == "_unassigned":
                slot["name"] = "Не назначен"
            else:
                slot["name"] = op_names_map.get(op_id) or (req.operator_name or c_data.get("assigned_operator_name") or op_id)
        return slot

    for r in created_rows:
        status_counts[r.status] += 1
        c_key = r.consumable_type or "unknown"
        cons_data[c_key]["count"] += 1
        prio_data[r.priority or "normal"]["count"] += 1
        tag_data[r.tag or "—"]["count"] += 1
        slot = _op_bucket(r)
        slot["created_count"] += 1
        if (td := _take_seconds(r)) is not None:
            slot["take_durs"].append(td)
    for r in done_rows:
        c_key = r.consumable_type or "unknown"
        cons_data[c_key]["accounts"] += int(r.ad_accounts_count or 0)
        cons_data[c_key]["cost"] += float(r.cost or 0.0)
        prio_data[r.priority or "normal"]["accounts"] += int(r.ad_accounts_count or 0)
        prio_data[r.priority or "normal"]["cost"] += float(r.cost or 0.0)
        tag_data[r.tag or "—"]["accounts"] += int(r.ad_accounts_count or 0)
        tag_data[r.tag or "—"]["cost"] += float(r.cost or 0.0)
        slot = _op_bucket(r)
        slot["done_count"] += 1
        slot["accounts"] += int(r.ad_accounts_count or 0)
        slot["cost"] += float(r.cost or 0.0)
        if (wd := _work_seconds(r)) is not None:
            slot["work_durs"].append(wd)
        if (rd := _resolution_seconds(r)) is not None:
            slot["res_durs"].append(rd)
    for r in open_rows:
        _op_bucket(r)["open_count"] += 1

    max_op_cnt = max((v["created_count"] + v["open_count"] for v in op_stats.values()), default=0)
    by_operator = [
        {
            "key": k,
            "name": v["name"],
            "created_count": v["created_count"],
            "done_count": v["done_count"],
            "open_count": v["open_count"],
            "accounts": v["accounts"],
            "cost": round(v["cost"], 2),
            "cost_label": format_cost(v["cost"], currency) if v["cost"] else "",
            "median_take_seconds": _median(v["take_durs"]),
            "median_work_seconds": _median(v["work_durs"]),
            "median_resolution_seconds": _median(v["res_durs"]),
            "bar_pct": round(100.0 * (v["created_count"] + v["open_count"]) / max_op_cnt, 1) if max_op_cnt else 0.0,
        }
        for k, v in op_stats.items()
    ]
    by_operator.sort(key=lambda x: (-x["done_count"], -x["created_count"], x["name"].lower()))

    def _meter_list(raw: dict[str, dict[str, Any]], label_fn, *, limit: int = 10) -> list[dict[str, Any]]:
        max_cnt = max((v["count"] for v in raw.values()), default=0)
        items = [
            {
                "key": k,
                "name": label_fn(k),
                "count": v["count"],
                "accounts": v["accounts"],
                "cost": round(v["cost"], 2),
                "cost_label": format_cost(v["cost"], currency) if v["cost"] else "",
                "bar_pct": round(100.0 * v["count"] / max_cnt, 1) if max_cnt else 0.0,
            }
            for k, v in raw.items()
            if v["count"] > 0 or v["accounts"] > 0
        ]
        items.sort(key=lambda x: (-x["count"], -x["cost"], x["name"].lower()))
        return items[:limit]

    by_consumable = _meter_list(cons_data, consumable_label)
    by_priority = _meter_list(prio_data, priority_label)
    by_tag = _meter_list(tag_data, lambda k: k, limit=10)

    max_status_cnt = max(status_counts.values(), default=0)
    by_status = [
        {
            "key": key,
            "name": label,
            "count": status_counts.get(key, 0),
            "bar_pct": round(100.0 * status_counts.get(key, 0) / max_status_cnt, 1) if max_status_cnt else 0.0,
        }
        for key, label in STATUS_ORDER
        if status_counts.get(key, 0) > 0
    ]

    # Attach linked normalized ad accounts to recent rows
    recent_ids = [r.id for r in recent_rows]
    accounts_by_req: dict[int, list[FarmAdAccount]] = defaultdict(list)
    if recent_ids:
        acct_stmt = select(FarmAdAccount).where(FarmAdAccount.request_id.in_(recent_ids))
        if scoped_requester:
            acct_stmt = acct_stmt.where(FarmAdAccount.requester_tg_id == scoped_requester)
        for acct in db.scalars(acct_stmt.order_by(FarmAdAccount.id.asc())):
            if acct.request_id is not None:
                accounts_by_req[acct.request_id].append(acct)

    now_ts = current.timestamp()
    open_requests = [
        _row_view(r, zone, now_ts=now_ts, currency=currency, personal_view=personal_view)
        for r in open_rows[:50]
    ]
    recent = [
        _row_view(
            r,
            zone,
            now_ts=now_ts,
            currency=currency,
            accounts_by_req=accounts_by_req,
            personal_view=personal_view,
        )
        for r in recent_rows
    ]
    ad_accounts_view = _build_ad_accounts_view(
        db,
        zone=zone,
        currency=currency,
        operator=sel_op,
        tag=sel_tag,
        acct_q=sel_acct_q,
        requester_tg_id=scoped_requester,
        personal_view=personal_view,
    )

    if personal_view:
        by_operator = []
        by_tag = []
        speed_chart = None
        known_requesters: list[dict[str, str]] = []
        social_accounts: list[dict[str, Any]] = []
    else:
        known_requesters = _known_requesters(db, queue_key)
        social_accounts = _social_account_options(db)

    return {
        "queue_key": queue_key,
        "personal_view": personal_view,
        "period": bounds["period"],
        "range_label": bounds["range_label"],
        "date_from": bounds["date_from"],
        "date_to": bounds["date_to"],
        "prev_from": bounds["prev_from"],
        "prev_to": bounds["prev_to"],
        "next_from": bounds["next_from"],
        "next_to": bounds["next_to"],
        "bucket_unit": bucket_unit,
        "today": today.isoformat(),
        "week_from": week_from.isoformat(),
        "week_to": week_to.isoformat(),
        "month_from": month_from.isoformat(),
        "month_to": month_to.isoformat(),
        "days90_from": days90_from.isoformat(),
        "days90_to": days90_to.isoformat(),
        "status": sel_status,
        "consumable_type": sel_cons,
        "priority": sel_prio,
        "tag": sel_tag,
        "operator": sel_op,
        "request_kind": sel_kind,
        "acct_q": sel_acct_q,
        "status_options": STATUS_ORDER,
        "consumable_options": CONSUMABLE_TYPES,
        "priority_options": PRIORITIES,
        "tag_options": all_tags,
        "operator_options": operator_options,
        "request_kind_options": REQUEST_KIND_OPTIONS,
        "sasha_issue_kinds": SASHA_ISSUE_KINDS,
        "ad_account_status_options": AD_ACCOUNT_STATUS_OPTIONS,
        "egor_operator_tg_id": (settings.FARM_OPERATOR_EGOR_TG_ID or "").strip(),
        "sasha_operator_tg_id": (settings.FARM_OPERATOR_SASHA_TG_ID or "").strip(),
        "known_requesters": known_requesters,
        "social_accounts": social_accounts,
        "currency": currency,
        "stats": stats,
        "buckets": buckets,
        "volume_chart": volume_chart,
        "speed_chart": speed_chart,
        "by_operator": by_operator,
        "by_consumable": by_consumable,
        "by_priority": by_priority,
        "by_tag": by_tag,
        "by_status": by_status,
        "open_requests": open_requests,
        "recent": recent,
        "ad_accounts_view": ad_accounts_view,
    }
