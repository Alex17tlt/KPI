"""eCards external API adapter for pulling net card spend into `FarmAdAccount`.

Verified live endpoints on `https://ecardsnew.cab/api/modern/api-external/v1`:
- Auth: `Authorization: Bearer <ECARDS_API_KEY>`
- Card lookup: `GET /card?offset=0&limit=10&search=<card_number>`
- Transactions: `GET /transaction?offset=<n>&limit=100&filterCardId[]=<id>&filterTransactionType[]=card_operation`
Never logs or persists sensitive card fields (`cardCvv`, `cardExpire`, owner emails/tokens).
"""
from __future__ import annotations

import logging
import math
import re
import time
from collections import defaultdict
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FarmAdAccount

log = logging.getLogger("kpi.ecards_sync")

_CARD_STRIP_RE = re.compile(r"[\s\u00a0\-–—]+")
_CURRENCY_SYMBOLS: dict[str, str] = {
    "usd": "$",
    "eur": "€",
    "gbp": "£",
}


def enabled() -> bool:
    return bool((settings.ECARDS_API_KEY or "").strip() and (settings.ECARDS_BASE_URL or "").strip())


def _base_url() -> str:
    return (settings.ECARDS_BASE_URL or "https://ecardsnew.cab/api/modern/api-external/v1").strip().rstrip("/")


def _headers() -> dict[str, str]:
    tok = (settings.ECARDS_API_KEY or "").strip()
    return {"Authorization": f"Bearer {tok}", "Accept": "application/json"}


def _normalize_card(raw: Any) -> str:
    return _CARD_STRIP_RE.sub("", str(raw or "").strip())


def _currency_symbol(raw: Any) -> str:
    code = str(raw or "").strip().lower()
    if not code:
        return settings.FARM_REQUESTS_COST_CURRENCY or "$"
    return _CURRENCY_SYMBOLS.get(code, code.upper())


def _parse_amount(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        num = float(raw)
        return num if math.isfinite(num) else None
    text = str(raw).strip().replace(" ", "").replace("\u00a0", "").replace(",", ".")
    if not text:
        return None
    try:
        num = float(text)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def resolve_card(client: httpx.Client, card_number: str) -> tuple[int, str] | None:
    """Resolve full card number -> `(ecards_card_id, currency_symbol)` via `GET /card`."""
    digits = _normalize_card(card_number)
    if not digits:
        return None
    resp = client.get(
        f"{_base_url()}/card",
        params={"offset": 0, "limit": 10, "search": digits},
        headers=_headers(),
    )
    resp.raise_for_status()
    body = resp.json() or {}
    content = ((body.get("data") or {}).get("content")) or []
    for item in content:
        if not isinstance(item, dict):
            continue
        if _normalize_card(item.get("cardNumber")) != digits:
            continue
        cid = item.get("id")
        if cid is None:
            continue
        try:
            return int(cid), _currency_symbol(item.get("currency"))
        except (TypeError, ValueError):
            continue
    return None


def fetch_card_total_spend(
    client: httpx.Client,
    ecards_card_id: int,
    *,
    page_size: int = 100,
    max_pages: int = 50,
) -> float:
    """Sum net `card_operation` spend for one eCards card ID (`sub` adds, `add` subtracts)."""
    total = 0.0
    offset = 0
    limit = max(1, min(100, int(page_size)))
    for _ in range(max_pages):
        resp = client.get(
            f"{_base_url()}/transaction",
            params={
                "offset": offset,
                "limit": limit,
                "filterCardId[]": [int(ecards_card_id)],
                "filterTransactionType[]": ["card_operation"],
            },
            headers=_headers(),
        )
        resp.raise_for_status()
        body = resp.json() or {}
        data = body.get("data") or {}
        content = data.get("content") or []
        if not content:
            break
        for tx in content:
            if not isinstance(tx, dict):
                continue
            if str(tx.get("type") or "").strip().lower() != "card_operation":
                continue
            val = _parse_amount(tx.get("value"))
            if val is None:
                continue
            method = str(tx.get("method") or "").strip().lower()
            if method == "sub":
                total += val
            elif method == "add":
                total -= val
        if data.get("last") is True or len(content) < limit:
            break
        offset += limit
    rounded = round(total, 2)
    return 0.0 if rounded == 0.0 else rounded


def pull_card_spend(
    db: Session,
    *,
    card_numbers: set[str] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, int]:
    """Pull current total spend from eCards for every unique card linked to `FarmAdAccount`."""
    stats = {
        "cards_checked": 0,
        "cards_updated": 0,
        "cards_missing": 0,
        "cards_failed": 0,
        "accounts_updated": 0,
    }
    if not enabled():
        return stats

    stmt = select(FarmAdAccount).where(FarmAdAccount.card_number != "")
    rows = list(db.scalars(stmt))
    by_card: dict[str, list[FarmAdAccount]] = defaultdict(list)
    allowed = {_normalize_card(c) for c in card_numbers} if card_numbers is not None else None
    for row in rows:
        digits = _normalize_card(row.card_number)
        if not digits:
            continue
        if allowed is not None and digits not in allowed:
            continue
        by_card[digits].append(row)

    if not by_card:
        return stats

    now_ts = time.time()
    owns_client = client is None
    http = client or httpx.Client(timeout=20)
    try:
        for digits, accts in by_card.items():
            stats["cards_checked"] += 1
            cached_id = next((a.ecards_card_id for a in accts if a.ecards_card_id), None)
            cached_cur = next(
                (a.card_spend_currency for a in accts if a.card_spend_currency),
                settings.FARM_REQUESTS_COST_CURRENCY or "$",
            )
            try:
                if cached_id:
                    card_id, cur = int(cached_id), cached_cur
                else:
                    resolved = resolve_card(http, digits)
                    if resolved is None:
                        stats["cards_missing"] += 1
                        continue
                    card_id, cur = resolved
                total_spend = fetch_card_total_spend(http, card_id)
            except Exception as exc:
                stats["cards_failed"] += 1
                suffix = digits[-4:] if len(digits) >= 4 else digits
                log.warning("eCards spend sync failed for card *%s: %s", suffix, exc)
                continue

            for acct in accts:
                acct.ecards_card_id = card_id
                acct.card_spend = total_spend
                acct.card_spend_currency = cur
                acct.card_spend_synced_at = now_ts
                acct.updated_at = now_ts
                stats["accounts_updated"] += 1
            stats["cards_updated"] += 1
    finally:
        if owns_client:
            http.close()

    if stats["accounts_updated"]:
        db.commit()
    return stats
