"""eCards external API adapter for pulling net ad card spend into `FarmAdAccount`.

Verified live endpoints on `https://ecardsnew.cab/api/modern/api-external/v1`:
- Auth: `Authorization: Bearer <ECARDS_API_KEY>`
- Card lookup: `GET /card?offset=0&limit=10&search=<card_number>`
- Ledger transactions: `GET /transaction?offset=<n>&limit=100&filterCardId[]=<id>&filterTransactionType[]=card_operation`
- Card operations (for merchant/MCC filtering): `GET /card-operation?offset=<n>&limit=100&filterCardId[]=<id>`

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
_MCC_TRAILING_RE = re.compile(r",\s*(\d{4})\s*$")
_NORM_SEP_RE = re.compile(r"[\s*_\-–—./]+")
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


def _normalize_merchant(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    return _NORM_SEP_RE.sub(" ", text).strip()


def _csv_set(raw: str | None) -> set[str]:
    return {p.strip().lower() for p in str(raw or "").split(",") if p.strip()}


def _csv_norm_keywords(raw: str | None) -> tuple[str, ...]:
    out: list[str] = []
    for part in str(raw or "").split(","):
        norm = _normalize_merchant(part)
        if norm:
            out.append(norm)
    return tuple(out)


def extract_mcc(merchant_info: str | None) -> str:
    """Extract trailing 4-digit MCC from eCards `merchantInfo` (e.g. `..., US , 7311`)."""
    m = _MCC_TRAILING_RE.search(str(merchant_info or ""))
    return m.group(1) if m else ""


def is_ad_operation(
    merchant_info: str | None,
    *,
    ad_mccs: set[str] | None = None,
    ad_keywords: tuple[str, ...] | None = None,
    exclude_keywords: tuple[str, ...] | None = None,
) -> bool:
    """Return True if an operation looks ad-related based on MCC + merchant keywords.

    Order:
    1. Exclude keywords (e.g. openai, chatgpt, gemini, provisioning) always reject.
    2. Ad MCC allowlist (default: 7311 Advertising Services).
    3. Ad merchant keyword allowlist (catches e.g. GOOGLE*ADS under MCC 5818).
    """
    raw = str(merchant_info or "").strip()
    if not raw:
        return False
    norm = _normalize_merchant(raw)
    mcc = extract_mcc(raw)
    mccs = ad_mccs if ad_mccs is not None else _csv_set(settings.ECARDS_AD_MCCS)
    allow_kw = ad_keywords if ad_keywords is not None else _csv_norm_keywords(settings.ECARDS_AD_MERCHANT_KEYWORDS)
    deny_kw = exclude_keywords if exclude_keywords is not None else _csv_norm_keywords(settings.ECARDS_NON_AD_KEYWORDS)

    for kw in deny_kw:
        if kw in norm:
            return False
    if mcc and mcc in mccs:
        return True
    for kw in allow_kw:
        if kw in norm:
            return True
    return False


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


def fetch_card_operations_map(
    client: httpx.Client,
    ecards_card_id: int,
    *,
    page_size: int = 100,
    max_pages: int = 50,
) -> dict[int, dict[str, str]]:
    """Fetch `GET /card-operation` for a card and return `{op_id: {merchantInfo, type}}`."""
    ops: dict[int, dict[str, str]] = {}
    offset = 0
    limit = max(1, min(100, int(page_size)))
    for _ in range(max_pages):
        resp = client.get(
            f"{_base_url()}/card-operation",
            params={
                "offset": offset,
                "limit": limit,
                "filterCardId[]": [int(ecards_card_id)],
            },
            headers=_headers(),
        )
        resp.raise_for_status()
        body = resp.json() or {}
        data = body.get("data") or {}
        content = data.get("content") or []
        if not content:
            break
        for op in content:
            if not isinstance(op, dict):
                continue
            raw_id = op.get("id")
            if raw_id is None:
                continue
            try:
                op_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            ops[op_id] = {
                "merchantInfo": str(op.get("merchantInfo") or "").strip(),
                "type": str(op.get("type") or "").strip().lower(),
            }
        if data.get("last") is True or len(content) < limit:
            break
        offset += limit
    return ops


def fetch_card_spend_breakdown(
    client: httpx.Client,
    ecards_card_id: int,
    *,
    ad_only: bool = True,
    page_size: int = 100,
    max_pages: int = 50,
) -> dict[str, Any]:
    """Sum net `card_operation` spend for one card, optionally filtered to ad-only merchants.

    Joins each ledger `GET /transaction` row to `GET /card-operation` via `cardOperationId` so:
    - only balance-affecting transactions count (never `debit_declined`), and
    - non-ad subscriptions (e.g. OpenAI/ChatGPT, Gemini) are excluded from `ad_spend`.
    """
    ops_map = (
        fetch_card_operations_map(client, ecards_card_id, page_size=page_size, max_pages=max_pages)
        if ad_only
        else {}
    )
    ad_total = 0.0
    excluded_total = 0.0
    excluded_ops = 0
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
                signed = val
            elif method == "add":
                signed = -val
            else:
                continue

            if ad_only:
                raw_op_id = tx.get("cardOperationId")
                op_info: dict[str, str] | None = None
                if raw_op_id is not None:
                    try:
                        op_info = ops_map.get(int(raw_op_id))
                    except (TypeError, ValueError):
                        op_info = None
                if op_info is not None and op_info.get("type") == "debit_declined":
                    continue
                merchant_info = op_info.get("merchantInfo", "") if op_info else ""
                if not is_ad_operation(merchant_info):
                    excluded_total += signed
                    if val != 0.0:
                        excluded_ops += 1
                    continue

            ad_total += signed
        if data.get("last") is True or len(content) < limit:
            break
        offset += limit

    ad_rounded = round(ad_total, 2)
    excl_rounded = round(excluded_total, 2)
    return {
        "ad_spend": 0.0 if ad_rounded == 0.0 else ad_rounded,
        "excluded_spend": 0.0 if excl_rounded == 0.0 else excl_rounded,
        "excluded_ops": excluded_ops,
    }


def fetch_card_total_spend(
    client: httpx.Client,
    ecards_card_id: int,
    *,
    ad_only: bool = True,
    page_size: int = 100,
    max_pages: int = 50,
) -> float:
    """Return net `card_operation` spend (ad-only by default) for one eCards card ID."""
    return float(
        fetch_card_spend_breakdown(
            client, ecards_card_id, ad_only=ad_only, page_size=page_size, max_pages=max_pages
        )["ad_spend"]
    )


def pull_card_spend(
    db: Session,
    *,
    card_numbers: set[str] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, int | float]:
    """Pull current net ad spend from eCards for every unique card linked to `FarmAdAccount`."""
    stats: dict[str, int | float] = {
        "cards_checked": 0,
        "cards_updated": 0,
        "cards_missing": 0,
        "cards_failed": 0,
        "accounts_updated": 0,
        "excluded_ops": 0,
        "excluded_spend": 0.0,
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
            stats["cards_checked"] = int(stats["cards_checked"]) + 1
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
                        stats["cards_missing"] = int(stats["cards_missing"]) + 1
                        continue
                    card_id, cur = resolved
                breakdown = fetch_card_spend_breakdown(http, card_id, ad_only=True)
                total_spend = float(breakdown["ad_spend"])
                stats["excluded_ops"] = int(stats["excluded_ops"]) + int(breakdown["excluded_ops"])
                stats["excluded_spend"] = round(float(stats["excluded_spend"]) + float(breakdown["excluded_spend"]), 2)
            except Exception as exc:
                stats["cards_failed"] = int(stats["cards_failed"]) + 1
                suffix = digits[-4:] if len(digits) >= 4 else digits
                log.warning("eCards spend sync failed for card *%s: %s", suffix, exc)
                continue

            for acct in accts:
                acct.ecards_card_id = card_id
                acct.card_spend = total_spend
                acct.card_spend_currency = cur
                acct.card_spend_synced_at = now_ts
                acct.updated_at = now_ts
                stats["accounts_updated"] = int(stats["accounts_updated"]) + 1
            stats["cards_updated"] = int(stats["cards_updated"]) + 1
    finally:
        if owns_client:
            http.close()

    if stats["accounts_updated"]:
        db.commit()
    return stats
