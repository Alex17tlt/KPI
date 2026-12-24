"""Bootstrap initial admin/CFO users and optional editable starter dictionaries."""
from __future__ import annotations

import logging

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from fin_requests.config import settings
from fin_requests.models import (
    FinCurrency,
    FinDepartment,
    FinExpenseCategory,
    FinPaymentMethod,
    FinUrgency,
    FinUser,
)

log = logging.getLogger("fin.seed")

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


def seed_initial_data(db: Session, *, include_starter_dicts: bool | None = None) -> None:
    """Create initial admin/CFO accounts from env and starter dictionaries if empty."""
    use_starter = settings.seed_starter_dicts if include_starter_dicts is None else include_starter_dicts

    admin_ids = {raw_id.strip() for raw_id in settings.admin_tg_ids if raw_id.strip()}
    cfo_ids = {raw_id.strip() for raw_id in settings.cfo_tg_ids if raw_id.strip()} - admin_ids

    for tg_id in sorted(admin_ids):
        existing = db.scalar(select(FinUser).where(FinUser.tg_user_id == tg_id))
        if existing is None:
            db.add(
                FinUser(
                    full_name=f"Admin ({tg_id})",
                    tg_user_id=tg_id,
                    role="admin",
                    is_active=True,
                )
            )
            db.flush()
            log.info("Seeded main admin TG user_id=%s", tg_id)
        elif existing.role != "admin" or not existing.is_active:
            existing.role = "admin"
            existing.is_active = True

    for tg_id in sorted(cfo_ids):
        existing = db.scalar(select(FinUser).where(FinUser.tg_user_id == tg_id))
        if existing is None:
            db.add(
                FinUser(
                    full_name=f"CFO ({tg_id})",
                    tg_user_id=tg_id,
                    role="cfo",
                    is_active=True,
                )
            )
            db.flush()
            log.info("Seeded CFO TG user_id=%s", tg_id)
        elif existing.role not in ("admin", "cfo") or not existing.is_active:
            existing.role = "cfo"
            existing.is_active = True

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
