"""NocoDB Cloud REST v2 sync adapter for Sasha's ad account registry.

Verified base schema (`p0jg0tl3pwsecd7`): master table `Фарм общий` (`mmzzyjtcr57w56k`).
Push stays disabled (`NOCODB_PUSH_ENABLED=false`) until Sasha confirms which table
triggers his internal mirror automations into `У баеров` / `В бане`.
"""
from __future__ import annotations

import json
import logging
import math
import time
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.engine.calendar import tz
from app.models import FarmAdAccount
from app.services.farm_accounts import find_ad_account_by_id
from app.services.farm_requests_fields import normalize_account_id

log = logging.getLogger("kpi.nocodb_sync")

DEFAULT_FIELD_MAP: dict[str, str] = {
    "account_id": "Номер кабинета",
    "social_name": "Кинг",
    "bm_id": "БМ",
    "buyer": "Имя баера",
    "status": "Статус готовности",
    "synced_status": "Синхронизированный статус",
    "issued_at": "Дата выдачи",
    "spend": "Спенд баер",
    "farm_spend": "Спенд фарм",
    "cost": "Стоимость",
    "notes": "Примечания",
}

_STATUS_TO_LOCAL: dict[str, str] = {
    "в бане": "banned",
    "у баера": "active",
    "готов к выдаче": "active",
    "в работе": "active",
}


def enabled() -> bool:
    return bool((settings.NOCODB_API_TOKEN or "").strip() and (settings.NOCODB_TABLE_ID or "").strip())


def push_enabled() -> bool:
    return enabled() and bool(settings.NOCODB_PUSH_ENABLED)


def field_map() -> dict[str, str]:
    merged = dict(DEFAULT_FIELD_MAP)
    raw = (settings.NOCODB_FIELD_MAP_JSON or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if k and isinstance(v, str) and v.strip():
                        merged[str(k)] = v.strip()
        except ValueError:
            log.warning("Invalid NOCODB_FIELD_MAP_JSON; using defaults")
    return merged


def _headers() -> dict[str, str]:
    tok = (settings.NOCODB_API_TOKEN or "").strip()
    scheme = (settings.NOCODB_AUTH_SCHEME or "xc-token").strip().lower()
    auth = {"Authorization": f"Bearer {tok}"} if scheme == "bearer" else {"xc-token": tok}
    return {**auth, "Accept": "application/json", "Content-Type": "application/json"}


def _records_url() -> str:
    base = (settings.NOCODB_BASE_URL or "https://app.nocodb.com").rstrip("/")
    table_id = (settings.NOCODB_TABLE_ID or "").strip()
    return f"{base}/api/v2/tables/{table_id}/records"


def _parse_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 2) if math.isfinite(float(value)) else None
    text = str(value).strip().replace(" ", "").replace("\u00a0", "").replace(",", ".")
    for ch in ("$", "€", "£", "₽", "¥"):
        text = text.replace(ch, "")
    if not text:
        return None
    try:
        num = float(text)
    except ValueError:
        return None
    return round(num, 2) if math.isfinite(num) else None


def map_nocodb_status(raw_status: Any, synced_status: Any = None) -> tuple[str, str]:
    """Return `(normalized_status, raw_label)` from NocoDB status columns."""
    raw_text = str(raw_status or "").strip()
    synced_text = str(synced_status or "").strip()
    chosen = raw_text or synced_text
    if not chosen:
        return "unknown", ""
    mapped = _STATUS_TO_LOCAL.get(chosen.lower())
    if mapped:
        return mapped, chosen[:80]
    if synced_text and synced_text.lower() in _STATUS_TO_LOCAL:
        return _STATUS_TO_LOCAL[synced_text.lower()], chosen[:80]
    return "unknown", chosen[:80]


def _build_push_payload(acct: FarmAdAccount, fmap: dict[str, str]) -> dict[str, Any]:
    zone = tz(settings.TIMEZONE)
    issued_str = (
        datetime.fromtimestamp(acct.issued_at, tz=zone).strftime("%Y-%m-%d")
        if acct.issued_at
        else ""
    )
    buyer_label = (acct.requester_tag or acct.requester_name or acct.requester_tg_id or "").strip()
    notes_parts = []
    if acct.request_id:
        notes_parts.append(f"TG заявка #{acct.request_id}")
    if acct.requester_name:
        notes_parts.append(acct.requester_name)
    if acct.operator_name:
        notes_parts.append(f"фармер: {acct.operator_name}")

    payload: dict[str, Any] = {
        fmap["account_id"]: acct.account_id,
        fmap["status"]: "У баера",
    }
    if buyer_label:
        payload[fmap["buyer"]] = buyer_label
    if acct.social_name:
        payload[fmap["social_name"]] = acct.social_name
    if acct.bm_id:
        payload[fmap["bm_id"]] = acct.bm_id
    if issued_str:
        payload[fmap["issued_at"]] = issued_str
    if notes_parts:
        payload[fmap["notes"]] = " · ".join(notes_parts)
    return payload


def _find_remote_record_id(client: httpx.Client, account_id: str, fmap: dict[str, str]) -> str | None:
    col = fmap["account_id"]
    resp = client.get(
        _records_url(),
        params={"where": f"({col},eq,{account_id})", "limit": 1},
        headers=_headers(),
    )
    resp.raise_for_status()
    rows = (resp.json() or {}).get("list") or []
    if not rows:
        return None
    rid = rows[0].get("Id")
    return str(rid) if rid is not None else None


def push_account(db: Session, acct: FarmAdAccount, *, client: httpx.Client | None = None) -> bool:
    """Upsert one `FarmAdAccount` row into NocoDB and persist sync status."""
    if not push_enabled():
        return False
    fmap = field_map()
    payload = _build_push_payload(acct, fmap)
    owns_client = client is None
    http = client or httpx.Client(timeout=20)
    try:
        record_id = acct.nocodb_record_id or _find_remote_record_id(http, acct.account_id, fmap)
        if record_id:
            patch_payload = dict(payload)
            try:
                patch_payload["Id"] = int(record_id)
            except ValueError:
                patch_payload["Id"] = record_id
            resp = http.patch(_records_url(), json=patch_payload, headers=_headers())
        else:
            resp = http.post(_records_url(), json=payload, headers=_headers())
        resp.raise_for_status()
        body = resp.json() or {}
        if isinstance(body, dict) and body.get("Id") is not None:
            acct.nocodb_record_id = str(body["Id"])
        elif record_id:
            acct.nocodb_record_id = record_id
        acct.nocodb_sync_status = "synced"
        acct.nocodb_sync_error = ""
        acct.updated_at = time.time()
        db.commit()
        return True
    except Exception as exc:
        log.warning("NocoDB push failed for account %s: %s", acct.account_id, exc)
        acct.nocodb_sync_status = "failed"
        acct.nocodb_sync_error = str(exc)[:500]
        acct.updated_at = time.time()
        db.commit()
        return False
    finally:
        if owns_client:
            http.close()


def push_request_accounts(req_id: int, db: Session | None = None) -> dict[str, int]:
    """Best-effort push of all ad accounts issued by a completed request."""
    counts = {"synced": 0, "failed": 0, "skipped": 0}
    if not push_enabled():
        return counts

    def _run(session: Session) -> dict[str, int]:
        rows = list(
            session.scalars(
                select(FarmAdAccount).where(FarmAdAccount.request_id == req_id)
            )
        )
        if not rows:
            return counts
        with httpx.Client(timeout=20) as client:
            for acct in rows:
                if push_account(session, acct, client=client):
                    counts["synced"] += 1
                else:
                    counts["failed"] += 1
        return counts

    if db is not None:
        return _run(db)
    with SessionLocal() as session:
        return _run(session)


def push_pending_accounts(db: Session, *, limit: int = 50) -> dict[str, int]:
    """Retry pushing accounts in `pending` or `failed` state."""
    counts = {"synced": 0, "failed": 0}
    if not push_enabled():
        return counts
    rows = list(
        db.scalars(
            select(FarmAdAccount)
            .where(FarmAdAccount.nocodb_sync_status.in_(("pending", "failed")))
            .order_by(FarmAdAccount.updated_at.asc())
            .limit(limit)
        )
    )
    if not rows:
        return counts
    with httpx.Client(timeout=20) as client:
        for acct in rows:
            if push_account(db, acct, client=client):
                counts["synced"] += 1
            else:
                counts["failed"] += 1
    return counts


def pull_spend_and_status(db: Session, *, page_size: int = 200, max_pages: int = 50) -> dict[str, int]:
    """Page through NocoDB records and update local `FarmAdAccount` spend & status."""
    stats = {"scanned": 0, "updated": 0, "unmatched": 0}
    if not enabled():
        return stats

    fmap = field_map()
    id_col = fmap["account_id"]
    spend_col = fmap["spend"]
    farm_spend_col = fmap["farm_spend"]
    status_col = fmap["status"]
    synced_status_col = fmap["synced_status"]
    soc_col = fmap["social_name"]
    bm_col = fmap["bm_id"]
    now_ts = time.time()

    with httpx.Client(timeout=20) as client:
        offset = 0
        for _ in range(max_pages):
            resp = client.get(
                _records_url(),
                params={"limit": page_size, "offset": offset},
                headers=_headers(),
            )
            resp.raise_for_status()
            data = resp.json() or {}
            rows = data.get("list") or []
            if not rows:
                break
            for row in rows:
                stats["scanned"] += 1
                ext_id = normalize_account_id(row.get(id_col))
                if not ext_id:
                    continue
                acct = find_ad_account_by_id(db, ext_id)
                if acct is None:
                    stats["unmatched"] += 1
                    continue
                if row.get("Id") is not None:
                    acct.nocodb_record_id = str(row["Id"])
                new_status, raw_status = map_nocodb_status(row.get(status_col), row.get(synced_status_col))
                if raw_status:
                    acct.nocodb_raw_status = raw_status
                if new_status != "unknown":
                    acct.status = new_status
                buyer_spend = _parse_float(row.get(spend_col))
                if buyer_spend is not None:
                    acct.spend = buyer_spend
                farm_spend = _parse_float(row.get(farm_spend_col))
                if farm_spend is not None:
                    acct.farm_spend = farm_spend
                soc_val = str(row.get(soc_col) or "").strip()
                if soc_val and not acct.social_name:
                    acct.social_name = soc_val[:300]
                bm_val = str(row.get(bm_col) or "").strip()
                if bm_val and not acct.bm_id:
                    acct.bm_id = bm_val[:120]
                acct.spend_synced_at = now_ts
                acct.updated_at = now_ts
                if acct.nocodb_sync_status == "pending":
                    acct.nocodb_sync_status = "synced"
                stats["updated"] += 1
            page_info = data.get("pageInfo") or {}
            if page_info.get("isLastPage") or len(rows) < page_size:
                break
            offset += page_size

    if stats["updated"]:
        db.commit()
    return stats
