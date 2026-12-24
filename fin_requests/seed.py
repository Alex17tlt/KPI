"""Bootstrap privileged users from env and optional editable starter dictionaries."""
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


def _env_ids(values: tuple[str, ...]) -> set[str]:
    return {raw_id.strip() for raw_id in values if raw_id.strip()}


def _seed_tg_user(db: Session, tg_id: str, *, role: str, label: str, keep_roles: tuple[str, ...]) -> None:
    existing = db.scalar(select(FinUser).where(FinUser.tg_user_id == tg_id))
    if existing is None:
        db.add(
            FinUser(
                full_name=f"{label} ({tg_id})",
                tg_user_id=tg_id,
                role=role,
                is_active=True,
            )
        )
        db.flush()
        log.info("Seeded %s TG user_id=%s", role, tg_id)
        return
    if existing.role not in keep_roles:
        existing.role = role
    if not existing.is_active:
        existing.is_active = True


def _seed_slack_worker(db: Session, slack_id: str) -> None:
    existing = db.scalar(select(FinUser).where(FinUser.slack_user_id == slack_id))
    if existing is None:
        db.add(
            FinUser(
                full_name=f"Fin worker ({slack_id})",
                slack_user_id=slack_id,
                role="fin_worker",
                is_active=True,
            )
        )
        db.flush()
        log.info("Seeded fin_worker Slack user_id=%s", slack_id)
        return
    if existing.role in ("admin", "cfo"):
        return
    if existing.role != "fin_worker":
        existing.role = "fin_worker"
    if not existing.is_active:
        existing.is_active = True


def seed_initial_data(db: Session, *, include_starter_dicts: bool | None = None) -> None:
    """Create privileged accounts from env and starter dictionaries if empty."""
    use_starter = settings.seed_starter_dicts if include_starter_dicts is None else include_starter_dicts

    admin_ids = _env_ids(settings.admin_tg_ids)
    cfo_ids = _env_ids(settings.cfo_tg_ids) - admin_ids
    worker_tg_ids = _env_ids(settings.worker_tg_ids) - admin_ids - cfo_ids
    worker_slack_ids = _env_ids(settings.worker_slack_ids)

    for tg_id in sorted(admin_ids):
        _seed_tg_user(db, tg_id, role="admin", label="Admin", keep_roles=("admin",))

    for tg_id in sorted(cfo_ids):
        _seed_tg_user(db, tg_id, role="cfo", label="CFO", keep_roles=("admin", "cfo"))

    for tg_id in sorted(worker_tg_ids):
        existing = db.scalar(select(FinUser).where(FinUser.tg_user_id == tg_id))
        if existing is not None and existing.role in ("admin", "cfo"):
            continue
        _seed_tg_user(db, tg_id, role="fin_worker", label="Fin worker", keep_roles=("fin_worker",))

    for slack_id in sorted(worker_slack_ids):
        _seed_slack_worker(db, slack_id)

    env_worker_tg_ids = _env_ids(settings.worker_tg_ids)
    for user in db.scalars(select(FinUser).where(FinUser.role == "fin_worker")):
        tg_ok = bool(user.tg_user_id and user.tg_user_id in env_worker_tg_ids)
        slack_ok = bool(user.slack_user_id and user.slack_user_id in worker_slack_ids)
        if tg_ok or slack_ok:
            continue
        user.role = "requester"
        log.info("Demoted leftover fin_worker id=%s to requester; IDs are not in .env", user.id)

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
