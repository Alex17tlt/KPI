"""Normalized social account & ad account ledger for farm requests."""
from __future__ import annotations

import time

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FarmAdAccount, FarmRequest, FarmSocialAccount
from app.services.farm_requests_fields import normalize_account_id, parse_ad_account_ids, parse_issued_values


def find_requester_socials(
    db: Session,
    *,
    tg_user_id: str,
    tag: str = "",
    limit: int = 20,
) -> list[FarmSocialAccount]:
    """Return active social accounts matching either requester TG user ID or tag."""
    uid = str(tg_user_id or "").strip()
    clean_tag = str(tag or "").strip()
    conds = []
    if uid:
        conds.append(FarmSocialAccount.owner_tg_id == uid)
    if clean_tag:
        conds.append(FarmSocialAccount.owner_tag == clean_tag)
    if not conds:
        return []
    rows = list(
        db.scalars(
            select(FarmSocialAccount)
            .where(FarmSocialAccount.active.is_(True), or_(*conds))
            .order_by(FarmSocialAccount.updated_at.desc(), FarmSocialAccount.id.desc())
            .limit(max(limit * 2, 20))
        )
    )
    seen: set[tuple[str, str]] = set()
    unique: list[FarmSocialAccount] = []
    for row in rows:
        key = ((row.name or "").strip().lower(), (row.bm_id or "").strip().lower())
        if not key[0] or key in seen:
            continue
        seen.add(key)
        unique.append(row)
        if len(unique) >= limit:
            break
    return unique


def find_ad_account_by_id(db: Session, raw_id: str) -> FarmAdAccount | None:
    """Case-insensitive lookup of an issued ad account by normalized external ID."""
    norm = normalize_account_id(raw_id)
    if not norm:
        return None
    exact = db.scalar(select(FarmAdAccount).where(FarmAdAccount.account_id == norm).limit(1))
    if exact is not None:
        return exact
    return db.scalar(
        select(FarmAdAccount)
        .where(func.lower(FarmAdAccount.account_id) == norm.lower())
        .limit(1)
    )


def _upsert_social_account(
    db: Session,
    *,
    name: str,
    bm_id: str,
    owner_tg_id: str,
    owner_tag: str,
    operator_tg_id: str | None,
    operator_name: str,
    source_request_id: int | None,
    ts: float,
) -> FarmSocialAccount | None:
    clean_name = (name or "").strip()[:300]
    if not clean_name:
        return None
    clean_bm = (bm_id or "").strip()[:120]
    clean_owner = str(owner_tg_id or "").strip()[:32]
    clean_tag = (owner_tag or "").strip()[:120]

    existing = db.scalar(
        select(FarmSocialAccount)
        .where(
            FarmSocialAccount.owner_tg_id == clean_owner,
            func.lower(FarmSocialAccount.name) == clean_name.lower(),
        )
        .order_by(FarmSocialAccount.id.desc())
        .limit(1)
    )
    if existing is None and clean_tag:
        existing = db.scalar(
            select(FarmSocialAccount)
            .where(
                FarmSocialAccount.owner_tag == clean_tag,
                func.lower(FarmSocialAccount.name) == clean_name.lower(),
            )
            .order_by(FarmSocialAccount.id.desc())
            .limit(1)
        )
    if existing is not None:
        if clean_bm and not existing.bm_id:
            existing.bm_id = clean_bm
        elif clean_bm:
            existing.bm_id = clean_bm
        if clean_tag:
            existing.owner_tag = clean_tag
        if clean_owner and not existing.owner_tg_id:
            existing.owner_tg_id = clean_owner
        if operator_tg_id:
            existing.operator_tg_id = str(operator_tg_id)[:32]
        if operator_name:
            existing.operator_name = operator_name[:200]
        existing.active = True
        existing.updated_at = ts
        return existing

    soc = FarmSocialAccount(
        name=clean_name,
        bm_id=clean_bm,
        owner_tg_id=clean_owner,
        owner_tag=clean_tag,
        operator_tg_id=str(operator_tg_id)[:32] if operator_tg_id else None,
        operator_name=(operator_name or "")[:200],
        source_request_id=source_request_id,
        active=True,
        created_at=ts,
        updated_at=ts,
    )
    db.add(soc)
    db.flush()
    return soc


def record_issued_assets(
    db: Session,
    req: FarmRequest,
    *,
    mark_nocodb_pending: bool = False,
    currency: str | None = None,
) -> list[FarmAdAccount]:
    """Upsert social account and normalized ad account rows for a completed request."""
    c_data = req.creation_data_json or {}
    d_data = req.completion_data_json or {}
    ts = float(req.resolved_at or req.updated_at or time.time())
    cur = (currency or settings.FARM_REQUESTS_COST_CURRENCY or "$").strip() or "$"

    kind = str(req.request_kind or c_data.get("request_kind") or "").strip()
    soc_name = str(d_data.get("soc_name") or c_data.get("target_soc") or "").strip()
    bm_id = str(d_data.get("bm_id") or c_data.get("bm_id") or "").strip()
    soc_id_hint = c_data.get("social_account_id")

    if kind == "issue_soc":
        names = d_data.get("soc_names") if isinstance(d_data.get("soc_names"), list) else parse_issued_values(
            d_data.get("soc_names_text") or d_data.get("soc_name") or ""
        )
        for name in names:
            _upsert_social_account(
                db,
                name=str(name),
                bm_id="",
                owner_tg_id=req.requester_tg_id,
                owner_tag=req.tag,
                operator_tg_id=req.operator_tg_id,
                operator_name=req.operator_name,
                source_request_id=req.id,
                ts=ts,
            )
        db.flush()
        return []

    social: FarmSocialAccount | None = None
    if soc_id_hint:
        try:
            social = db.get(FarmSocialAccount, int(soc_id_hint))
        except (TypeError, ValueError):
            social = None
    if social is None and soc_name:
        social = _upsert_social_account(
            db,
            name=soc_name,
            bm_id=bm_id,
            owner_tg_id=req.requester_tg_id,
            owner_tag=req.tag,
            operator_tg_id=req.operator_tg_id,
            operator_name=req.operator_name,
            source_request_id=req.id,
            ts=ts,
        )
    elif social is not None and bm_id:
        social.bm_id = bm_id[:120]
        social.updated_at = ts

    if social is not None:
        if not soc_name:
            soc_name = social.name
        if not bm_id:
            bm_id = social.bm_id

    if kind == "issue_bm":
        if social is not None and bm_id:
            for acct in db.scalars(select(FarmAdAccount).where(FarmAdAccount.social_account_id == social.id)):
                acct.bm_id = bm_id[:120]
                if mark_nocodb_pending and acct.nocodb_sync_status == "skipped":
                    acct.nocodb_sync_status = "pending"
                acct.updated_at = ts
        db.flush()
        return []

    if kind == "issue_fan_page":
        db.flush()
        return []

    raw_ids = d_data.get("ad_account_ids_list")
    if isinstance(raw_ids, list) and raw_ids:
        account_ids = parse_ad_account_ids(" ".join(str(x) for x in raw_ids))
    else:
        account_ids = parse_ad_account_ids(d_data.get("ad_account_ids") or "")

    card_map: dict[str, str] = {}
    raw_cards = d_data.get("ad_account_cards")
    if isinstance(raw_cards, list):
        for item in raw_cards:
            if not isinstance(item, dict):
                continue
            aid = normalize_account_id(item.get("account_id"))
            card = str(item.get("card_number") or "").strip()[:64]
            if aid and card:
                card_map[aid.lower()] = card

    created_or_updated: list[FarmAdAccount] = []
    for ext_id in account_ids:
        card_number = card_map.get(ext_id.lower(), "")
        acct = find_ad_account_by_id(db, ext_id)
        if acct is None:
            acct = FarmAdAccount(
                account_id=ext_id,
                request_id=req.id,
                social_account_id=social.id if social is not None else None,
                social_name=soc_name[:300],
                bm_id=bm_id[:120],
                card_number=card_number,
                requester_tg_id=str(req.requester_tg_id or "")[:32],
                requester_name=str(req.requester_name or "")[:200],
                requester_tag=str(req.tag or "")[:120],
                operator_tg_id=str(req.operator_tg_id)[:32] if req.operator_tg_id else None,
                operator_name=str(req.operator_name or "")[:200],
                status="active",
                nocodb_raw_status="",
                spend=None,
                farm_spend=None,
                spend_currency=cur,
                nocodb_sync_status="pending" if mark_nocodb_pending else "skipped",
                nocodb_sync_error="",
                issued_at=ts,
                updated_at=ts,
            )
            db.add(acct)
        else:
            if acct.request_id is None:
                acct.request_id = req.id
            if social is not None and acct.social_account_id is None:
                acct.social_account_id = social.id
            if soc_name and not acct.social_name:
                acct.social_name = soc_name[:300]
            if bm_id and not acct.bm_id:
                acct.bm_id = bm_id[:120]
            if card_number:
                acct.card_number = card_number
            if req.requester_tg_id and not acct.requester_tg_id:
                acct.requester_tg_id = str(req.requester_tg_id)[:32]
            if req.requester_name and not acct.requester_name:
                acct.requester_name = str(req.requester_name)[:200]
            if req.tag and not acct.requester_tag:
                acct.requester_tag = str(req.tag)[:120]
            if req.operator_tg_id and not acct.operator_tg_id:
                acct.operator_tg_id = str(req.operator_tg_id)[:32]
            if req.operator_name and not acct.operator_name:
                acct.operator_name = str(req.operator_name)[:200]
            if mark_nocodb_pending and acct.nocodb_sync_status == "skipped":
                acct.nocodb_sync_status = "pending"
            acct.updated_at = ts
        created_or_updated.append(acct)

    db.flush()
    return created_or_updated


def backfill_accounts_from_requests(db: Session) -> dict[str, int]:
    """Idempotently populate social/ad account tables from historical completed requests."""
    done_reqs = list(
        db.scalars(
            select(FarmRequest)
            .where(FarmRequest.status == "done")
            .order_by(FarmRequest.resolved_at.asc(), FarmRequest.id.asc())
        )
    )
    existing_accts = {r.lower() for r in db.scalars(select(FarmAdAccount.account_id))}
    existing_socials = len(list(db.scalars(select(FarmSocialAccount.id))))
    processed = 0
    for req in done_reqs:
        d_data = req.completion_data_json or {}
        if not (
            d_data.get("ad_account_ids")
            or d_data.get("soc_name")
            or d_data.get("soc_names")
            or d_data.get("bm_id")
            or d_data.get("fan_page_ids")
        ):
            continue
        ids = parse_ad_account_ids(d_data.get("ad_account_ids") or "")
        if ids and all(i.lower() in existing_accts for i in ids):
            continue
        if not ids and req.request_kind in ("issue_soc", "issue_bm", "issue_fan_page"):
            already = db.scalar(
                select(FarmSocialAccount.id).where(FarmSocialAccount.source_request_id == req.id).limit(1)
            )
            if already is not None and req.request_kind != "issue_bm":
                continue
        record_issued_assets(db, req, mark_nocodb_pending=False)
        for i in ids:
            existing_accts.add(i.lower())
        processed += 1
    if processed:
        db.commit()
    total_socials = len(list(db.scalars(select(FarmSocialAccount.id))))
    return {"requests_processed": processed, "socials_added": max(0, total_socials - existing_socials)}


def create_manual_social_account(
    db: Session,
    *,
    name: str,
    bm_id: str = "",
    owner_tg_id: str = "",
    owner_tag: str = "",
    operator_tg_id: str | None = None,
    operator_name: str = "",
    now: float | None = None,
) -> FarmSocialAccount:
    """Create or update a social account ("кинг" / соц) entered manually in the web UI."""
    ts = time.time() if now is None else float(now)
    soc = _upsert_social_account(
        db,
        name=name,
        bm_id=bm_id,
        owner_tg_id=owner_tg_id,
        owner_tag=owner_tag,
        operator_tg_id=operator_tg_id,
        operator_name=operator_name,
        source_request_id=None,
        ts=ts,
    )
    if soc is None:
        raise ValueError("Поле «Название соца» обязательно для заполнения.")
    db.commit()
    db.refresh(soc)
    return soc


def create_manual_ad_account(
    db: Session,
    *,
    account_id: str,
    card_number: str = "",
    social_account_id: int | None = None,
    social_name: str = "",
    bm_id: str = "",
    requester_tg_id: str = "",
    requester_name: str = "",
    requester_tag: str = "",
    operator_tg_id: str | None = None,
    operator_name: str = "",
    status: str = "active",
    spend: float | None = None,
    farm_spend: float | None = None,
    issued_at: float | None = None,
    currency: str | None = None,
) -> FarmAdAccount:
    """Insert a manually entered ad account into the ledger."""
    norm_id = normalize_account_id(account_id)
    if not norm_id:
        raise ValueError("Поле «ID кабинета» обязательно для заполнения.")
    if find_ad_account_by_id(db, norm_id) is not None:
        raise ValueError(f"Рекламный кабинет {norm_id} уже есть в реестре.")

    ts = time.time() if issued_at is None else float(issued_at)
    cur = (currency or settings.FARM_REQUESTS_COST_CURRENCY or "$").strip() or "$"
    clean_soc_name = (social_name or "").strip()[:300]
    clean_bm_id = (bm_id or "").strip()[:120]

    social: FarmSocialAccount | None = None
    if social_account_id:
        social = db.get(FarmSocialAccount, int(social_account_id))
        if social is not None:
            if not clean_soc_name:
                clean_soc_name = social.name
            if not clean_bm_id:
                clean_bm_id = social.bm_id
            elif not social.bm_id:
                social.bm_id = clean_bm_id
                social.updated_at = ts
    elif clean_soc_name:
        social = _upsert_social_account(
            db,
            name=clean_soc_name,
            bm_id=clean_bm_id,
            owner_tg_id=requester_tg_id,
            owner_tag=requester_tag,
            operator_tg_id=operator_tg_id,
            operator_name=operator_name,
            source_request_id=None,
            ts=ts,
        )

    acct = FarmAdAccount(
        account_id=norm_id[:120],
        request_id=None,
        social_account_id=social.id if social is not None else None,
        social_name=clean_soc_name,
        bm_id=clean_bm_id,
        card_number=(card_number or "").strip()[:64],
        requester_tg_id=str(requester_tg_id or "")[:32],
        requester_name=str(requester_name or "")[:200],
        requester_tag=str(requester_tag or "")[:120],
        operator_tg_id=str(operator_tg_id)[:32] if operator_tg_id else None,
        operator_name=str(operator_name or "")[:200],
        status=status,
        nocodb_raw_status="",
        spend=spend,
        farm_spend=farm_spend,
        spend_currency=cur,
        nocodb_sync_status="skipped",
        nocodb_sync_error="",
        issued_at=ts,
        updated_at=ts,
    )
    db.add(acct)
    db.commit()
    db.refresh(acct)
    return acct
