"""Bootstrap privileged users from `privileged_users.py` and starter dictionaries."""
from __future__ import annotations

import logging
import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from fin_requests import privileged_users
from fin_requests.config import settings
from fin_requests.models import (
    PRIVILEGED_ROLES,
    FinCurrency,
    FinDepartment,
    FinExpenseCategory,
    FinPaymentMethod,
    FinUrgency,
    FinUser,
)

log = logging.getLogger("fin.seed")

# Ordered from highest to lowest precedence.
PRIVILEGED_ROLE_ORDER = ("admin", "cfo", "fin_worker")

# Editable starter values — seeded ONLY when a dictionary table is completely empty.
STARTER_CURRENCIES = [
    ("USD", "Доллар США", 2, 10),
    ("EUR", "Евро", 2, 20),
    ("RUB", "Российский рубль", 2, 30),
    ("USDT", "Tether USDT", 2, 40),
]

STARTER_URGENCIES = [
    ("Обычная", 10, False),
    ("Срочная", 20, True),
    ("Критическая", 30, True),
]

STARTER_METHODS = [
    ("USDT (TRC-20)", True, 10),
    ("Банковский перевод", False, 20),
    ("Карта", False, 30),
]


def _clean_id(raw: object) -> str | None:
    if raw is None:
        return None
    val = str(raw).strip()
    return val or None


def _clean_slack_id(raw: object) -> str | None:
    val = _clean_id(raw)
    return val.upper() if val else None


def iter_configured_privileged_users() -> list[dict[str, str | None]]:
    """Return deduplicated privileged entries from `privileged_users.PRIVILEGED_USERS`.

    Precedence: admin > cfo > fin_worker.
    """
    raw_map = privileged_users.PRIVILEGED_USERS
    seen_tg: set[str] = set()
    seen_slack: set[str] = set()
    result: list[dict[str, str | None]] = []

    for role in PRIVILEGED_ROLE_ORDER:
        entries = raw_map.get(role) or []
        for entry in entries:
            name = str(entry.get("name") or "").strip()
            tg_id = _clean_id(entry.get("tg_id"))
            slack_id = _clean_slack_id(entry.get("slack_id"))
            if not tg_id and not slack_id:
                log.warning("Skipping %s entry %r in privileged_users.py: no tg_id or slack_id", role, name)
                continue
            if (tg_id and tg_id in seen_tg) or (slack_id and slack_id in seen_slack):
                log.warning(
                    "Skipping duplicate/lower-precedence %s entry %r (tg=%s, slack=%s)",
                    role,
                    name,
                    tg_id,
                    slack_id,
                )
                continue
            if tg_id:
                seen_tg.add(tg_id)
            if slack_id:
                seen_slack.add(slack_id)
            if not name:
                label = {"admin": "Admin", "cfo": "CFO", "fin_worker": "Fin worker"}[role]
                name = f"{label} ({tg_id or slack_id})"
            result.append(
                {
                    "role": role,
                    "name": name,
                    "tg_id": tg_id,
                    "slack_id": slack_id,
                }
            )
    return result


def is_finance_department_name(name: str | None) -> bool:
    """Return True if a department name represents the Finance department."""
    norm = re.sub(r"[\s._-]+", " ", (name or "").strip().lower().replace("ё", "е"))
    if not norm:
        return False
    tokens = set(norm.split())
    if "финанс" in norm or "финотдел" in norm or "finance" in norm:
        return True
    if "фин" in tokens or "fin" in tokens:
        return True
    return False


def _find_matching_user(db: Session, tg_id: str | None, slack_id: str | None) -> FinUser | None:
    by_tg = db.scalar(select(FinUser).where(FinUser.tg_user_id == tg_id)) if tg_id else None
    by_sl = db.scalar(select(FinUser).where(FinUser.slack_user_id == slack_id)) if slack_id else None
    if by_tg is not None and by_sl is not None and by_tg.id != by_sl.id:
        raise ValueError(
            f"Конфликт в privileged_users.py: tg_id={tg_id} и slack_id={slack_id} "
            f"привязаны к разным записям в БД (id={by_tg.id} и id={by_sl.id})."
        )
    return by_tg or by_sl


def seed_initial_data(db: Session, *, include_starter_dicts: bool | None = None) -> None:
    """Sync privileged accounts from `privileged_users.py` and starter dictionaries if empty."""
    use_starter = settings.seed_starter_dicts if include_starter_dicts is None else include_starter_dicts

    configured = iter_configured_privileged_users()
    if not configured:
        log.warning(
            "privileged_users.PRIVILEGED_USERS is empty — no admin/cfo/fin_worker accounts configured!"
        )

    keep_user_ids: set[int] = set()
    for entry in configured:
        role = entry["role"]
        name = entry["name"]
        tg_id = entry["tg_id"]
        slack_id = entry["slack_id"]
        assert role is not None and name is not None

        existing = _find_matching_user(db, tg_id, slack_id)
        if existing is None:
            user = FinUser(
                full_name=name,
                tg_user_id=tg_id,
                slack_user_id=slack_id,
                role=role,
                is_active=True,
            )
            db.add(user)
            db.flush()
            keep_user_ids.add(user.id)
            log.info("Seeded %s %r (tg=%s, slack=%s)", role, name, tg_id, slack_id)
        else:
            existing.full_name = name
            existing.tg_user_id = tg_id
            existing.slack_user_id = slack_id
            existing.role = role
            existing.is_active = True
            db.flush()
            keep_user_ids.add(existing.id)

    for user in db.scalars(select(FinUser).where(FinUser.role.in_(PRIVILEGED_ROLES))):
        if user.id in keep_user_ids:
            continue
        old_role = user.role
        user.role = "requester"
        log.info(
            "Demoted leftover %s id=%s to requester; not present in privileged_users.py",
            old_role,
            user.id,
        )

    if use_starter:
        if db.scalar(select(func.count()).select_from(FinCurrency)) == 0:
            for code, name, decimals, order in STARTER_CURRENCIES:
                db.add(FinCurrency(code=code, name=name, decimals=decimals, sort_order=order, is_active=True))
        if db.scalar(select(func.count()).select_from(FinUrgency)) == 0:
            for name, priority, is_urgent in STARTER_URGENCIES:
                db.add(FinUrgency(name=name, priority=priority, is_urgent=is_urgent, is_active=True))
        if db.scalar(select(func.count()).select_from(FinPaymentMethod)) == 0:
            for name, requires_hash, order in STARTER_METHODS:
                db.add(FinPaymentMethod(name=name, requires_hash=requires_hash, sort_order=order, is_active=True))
        if db.scalar(select(func.count()).select_from(FinDepartment)) == 0:
            db.add(FinDepartment(name="Общий отдел (редактировать в админке)", sort_order=10, is_active=True))
        if db.scalar(select(func.count()).select_from(FinExpenseCategory)) == 0:
            db.add(FinExpenseCategory(name="Прочее (редактировать в админке)", sort_order=10, is_active=True))

    db.commit()
