import logging
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Department, MonthRecord, RuleVersion, User
from app.rules import load_template
from app.security import hash_password

log = logging.getLogger("kpi.bootstrap")

_ACCOUNTING_INPUTS = {"expenses", "cost_percent"}
_OLD_ACCOUNTING_NOTE = "Расходы направления и выполнение заявок только отслеживаются и на бонус не влияют."
_NEW_ACCOUNTING_NOTE = "Выполнение заявок только отслеживается и на бонус не влияет."


def _accounting_fulfilment_metric() -> dict:
    tpl = load_template("accounting_olesya").model_dump(mode="json")
    return next(m for m in tpl["metrics"] if m.get("key") == "fulfilment_percent")


def _without_accounting_inputs(raw: dict) -> dict | None:
    """Drop retired accounting cost inputs and ensure fulfilment_percent is present."""
    if raw.get("version") != "accounting1":
        return None
    metrics = list(raw.get("metrics") or [])
    kept = [m for m in metrics if not isinstance(m, dict) or m.get("key") not in _ACCOUNTING_INPUTS]
    changed = len(kept) != len(metrics)
    if not any(isinstance(m, dict) and m.get("key") == "fulfilment_percent" for m in kept):
        kept.append(_accounting_fulfilment_metric())
        changed = True
    orig_warnings = list(raw.get("warnings") or [])
    warnings = [
        _NEW_ACCOUNTING_NOTE if w == _OLD_ACCOUNTING_NOTE else w
        for w in orig_warnings
    ]
    if _NEW_ACCOUNTING_NOTE not in warnings:
        warnings.insert(0, _NEW_ACCOUNTING_NOTE)
    if warnings != orig_warnings:
        changed = True
    if not changed:
        return None
    updated = dict(raw)
    updated["metrics"] = kept
    updated["warnings"] = warnings
    return updated


_LEGACY_FARM_TABLES = (
    ("farm_egor_requests", "farm_requests"),
    ("farm_egor_tg_users", "farm_requests_tg_users"),
    ("farm_egor_tg_sessions", "farm_requests_tg_sessions"),
)


def _sqlite_table_exists(conn, name: str) -> bool:
    row = conn.execute(text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:name"), {"name": name}).first()
    return row is not None


def _sqlite_row_count(conn, name: str) -> int:
    return int(conn.execute(text(f"SELECT COUNT(*) FROM {name}")).scalar() or 0)


def migrate_legacy_farm_schema(bind: Engine) -> None:
    """Rename farm_egor_* tables to farm_requests_* before create_all can make empty copies."""
    if bind.dialect.name != "sqlite":
        return
    with bind.begin() as conn:
        conn.execute(text("PRAGMA foreign_keys=OFF"))
        for old, new in _LEGACY_FARM_TABLES:
            old_exists = _sqlite_table_exists(conn, old)
            new_exists = _sqlite_table_exists(conn, new)
            if not old_exists:
                continue
            if new_exists and _sqlite_row_count(conn, new) == 0:
                conn.execute(text(f"DROP TABLE {new}"))
                new_exists = False
            if not new_exists:
                conn.execute(text(f"ALTER TABLE {old} RENAME TO {new}"))
                log.info("Таблица %s переименована в %s", old, new)
        conn.execute(text("PRAGMA foreign_keys=ON"))


def _rewrite_legacy_farm_queue_keys(db: Session) -> None:
    try:
        db.execute(text("UPDATE farm_requests SET queue_key = 'farm_requests' WHERE queue_key = 'farm_egor'"))
        db.execute(text("UPDATE departments SET request_queue_key = 'farm_requests' WHERE request_queue_key = 'farm_egor'"))
        db.execute(text("UPDATE request_share_links SET queue_key = 'farm_requests' WHERE queue_key = 'farm_egor'"))
        db.commit()
    except Exception as e:
        log.warning("Миграция queue_key farm_egor: %s", e)
        db.rollback()


def bootstrap(db: Session) -> None:
    """Idempotent: ensure schema updates, the admin account, and the Finance department exist."""
    # Ensure upload directory exists
    Path("data/uploads/finance").mkdir(parents=True, exist_ok=True)

    # Migrate columns if existing SQLite table doesn't have them yet
    try:
        cols = {row[1] for row in db.execute(text("PRAGMA table_info(task_submissions)"))}
        if cols and "attachment_url" not in cols:
            db.execute(text("ALTER TABLE task_submissions ADD COLUMN attachment_url VARCHAR(1000)"))
            log.info("Добавлена колонка attachment_url в task_submissions")
        if cols and "attachment_name" not in cols:
            db.execute(text("ALTER TABLE task_submissions ADD COLUMN attachment_name VARCHAR(300)"))
            log.info("Добавлена колонка attachment_name в task_submissions")
        if cols and "blocker_override" not in cols:
            db.execute(text("ALTER TABLE task_submissions ADD COLUMN blocker_override BOOLEAN NOT NULL DEFAULT 0"))
            log.info("Добавлена колонка blocker_override в task_submissions")
        if cols and "blocker_override_note" not in cols:
            db.execute(text("ALTER TABLE task_submissions ADD COLUMN blocker_override_note TEXT NOT NULL DEFAULT ''"))
            log.info("Добавлена колонка blocker_override_note в task_submissions")
        db.commit()
    except Exception as e:
        log.warning("Миграция колонок task_submissions: %s", e)
        db.rollback()

    try:
        user_cols = {row[1] for row in db.execute(text("PRAGMA table_info(users)"))}
        if user_cols and "telegram_chat_id" not in user_cols:
            db.execute(text("ALTER TABLE users ADD COLUMN telegram_chat_id VARCHAR(32)"))
            log.info("Добавлена колонка telegram_chat_id в users")
        if user_cols and "telegram_link_code" not in user_cols:
            db.execute(text("ALTER TABLE users ADD COLUMN telegram_link_code VARCHAR(64)"))
            log.info("Добавлена колонка telegram_link_code в users")
        db.commit()
    except Exception as e:
        log.warning("Миграция колонок users: %s", e)
        db.rollback()

    try:
        work_cols = {row[1] for row in db.execute(text("PRAGMA table_info(work_items)"))}
        if work_cols and "deadline" not in work_cols:
            db.execute(text("ALTER TABLE work_items ADD COLUMN deadline VARCHAR(10)"))
            log.info("Добавлена колонка deadline в work_items")
        if work_cols and "attachment_url" not in work_cols:
            db.execute(text("ALTER TABLE work_items ADD COLUMN attachment_url VARCHAR(1000)"))
            db.execute(text("ALTER TABLE work_items ADD COLUMN attachment_name VARCHAR(300)"))
            log.info("Добавлены колонки вложения в work_items")
        if work_cols and "assigned" not in work_cols:
            db.execute(text("ALTER TABLE work_items ADD COLUMN assigned BOOLEAN NOT NULL DEFAULT 0"))
            db.execute(text("UPDATE work_items SET assigned = 1 WHERE created_by_id IN "
                            "(SELECT id FROM users WHERE role IN ('admin', 'founder'))"))
            log.info("Добавлена колонка assigned в work_items")
        work_cols = {row[1] for row in db.execute(text("PRAGMA table_info(work_items)"))}
        for col, ddl in (
            ("submitted_at", "ALTER TABLE work_items ADD COLUMN submitted_at VARCHAR(30)"),
            ("submitted_by", "ALTER TABLE work_items ADD COLUMN submitted_by VARCHAR(200) NOT NULL DEFAULT ''"),
            ("employee_comment", "ALTER TABLE work_items ADD COLUMN employee_comment TEXT NOT NULL DEFAULT ''"),
            ("review_comment", "ALTER TABLE work_items ADD COLUMN review_comment TEXT NOT NULL DEFAULT ''"),
            ("reviewed_at", "ALTER TABLE work_items ADD COLUMN reviewed_at VARCHAR(30)"),
            ("reviewed_by", "ALTER TABLE work_items ADD COLUMN reviewed_by VARCHAR(200) NOT NULL DEFAULT ''"),
        ):
            if work_cols and col not in work_cols:
                db.execute(text(ddl))
                log.info("Добавлена колонка %s в work_items", col)
        db.commit()
    except Exception as e:
        log.warning("Миграция колонок work_items: %s", e)
        db.rollback()

    try:
        req_cols = {row[1] for row in db.execute(text("PRAGMA table_info(account_requests)"))}
        if req_cols and "open_reason" not in req_cols:
            db.execute(text("ALTER TABLE account_requests ADD COLUMN open_reason TEXT"))
            log.info("Добавлена колонка open_reason в account_requests")
        if req_cols and "last_checked_reply_ts" not in req_cols:
            db.execute(text("ALTER TABLE account_requests ADD COLUMN last_checked_reply_ts FLOAT"))
            log.info("Добавлена колонка last_checked_reply_ts в account_requests")
        db.commit()
    except Exception as e:
        log.warning("Миграция колонок account_requests: %s", e)
        db.rollback()

    try:
        custom_cols = {row[1] for row in db.execute(text("PRAGMA table_info(custom_tasks)"))}
        if custom_cols and "attachment_url" not in custom_cols:
            db.execute(text("ALTER TABLE custom_tasks ADD COLUMN attachment_url VARCHAR(1000)"))
            db.execute(text("ALTER TABLE custom_tasks ADD COLUMN attachment_name VARCHAR(300)"))
            log.info("Добавлены колонки вложения в custom_tasks")
        if custom_cols:
            db.execute(text("UPDATE custom_tasks SET status = 'accepted' WHERE status = 'submitted'"))
            db.execute(text("UPDATE custom_tasks SET status = 'in_progress' WHERE status = 'declined'"))
        db.commit()
    except Exception as e:
        log.warning("Миграция колонок custom_tasks: %s", e)
        db.rollback()

    try:
        dept_cols = {row[1] for row in db.execute(text("PRAGMA table_info(departments)"))}
        if dept_cols and "request_queue_key" not in dept_cols:
            db.execute(text("ALTER TABLE departments ADD COLUMN request_queue_key VARCHAR(40)"))
            log.info("Добавлена колонка request_queue_key в departments")
        db.commit()
    except Exception as e:
        log.warning("Миграция колонок departments: %s", e)
        db.rollback()

    try:
        share_cols = {row[1] for row in db.execute(text("PRAGMA table_info(request_share_links)"))}
        if share_cols and "token_raw" not in share_cols:
            db.execute(text("ALTER TABLE request_share_links ADD COLUMN token_raw VARCHAR(200)"))
            log.info("Добавлена колонка token_raw в request_share_links")
        if share_cols and "requester_tg_id" not in share_cols:
            db.execute(text("ALTER TABLE request_share_links ADD COLUMN requester_tg_id VARCHAR(32)"))
            db.execute(text("CREATE INDEX IF NOT EXISTS ix_request_share_links_requester_tg_id ON request_share_links (requester_tg_id)"))
            log.info("Добавлена колонка requester_tg_id в request_share_links")
        db.commit()
    except Exception as e:
        log.warning("Миграция колонок request_share_links: %s", e)
        db.rollback()

    try:
        migrate_legacy_farm_schema(db.get_bind())
        farm_cols = {row[1] for row in db.execute(text("PRAGMA table_info(farm_requests)"))}
        if farm_cols and "request_kind" not in farm_cols:
            db.execute(text("ALTER TABLE farm_requests ADD COLUMN request_kind VARCHAR(30) NOT NULL DEFAULT ''"))
            log.info("Добавлена колонка request_kind в farm_requests")
        acct_cols = {row[1] for row in db.execute(text("PRAGMA table_info(farm_ad_accounts)"))}
        if acct_cols and "card_number" not in acct_cols:
            db.execute(text("ALTER TABLE farm_ad_accounts ADD COLUMN card_number VARCHAR(64) NOT NULL DEFAULT ''"))
            db.execute(text("CREATE INDEX IF NOT EXISTS ix_farm_ad_accounts_card_number ON farm_ad_accounts (card_number)"))
            log.info("Добавлена колонка card_number в farm_ad_accounts")
        if acct_cols:
            for col, ddl in (
                ("card_spend", "ALTER TABLE farm_ad_accounts ADD COLUMN card_spend FLOAT"),
                ("card_spend_currency", "ALTER TABLE farm_ad_accounts ADD COLUMN card_spend_currency VARCHAR(16) NOT NULL DEFAULT '$'"),
                ("card_spend_synced_at", "ALTER TABLE farm_ad_accounts ADD COLUMN card_spend_synced_at FLOAT"),
                ("ecards_card_id", "ALTER TABLE farm_ad_accounts ADD COLUMN ecards_card_id INTEGER"),
            ):
                if col not in acct_cols:
                    db.execute(text(ddl))
                    log.info("Добавлена колонка %s в farm_ad_accounts", col)
        db.commit()
        _rewrite_legacy_farm_queue_keys(db)
    except Exception as e:
        log.warning("Миграция колонок farm_requests: %s", e)
        db.rollback()

    try:
        from app.services.farm_accounts import backfill_accounts_from_requests

        stats = backfill_accounts_from_requests(db)
        if stats.get("requests_processed"):
            log.info("Заполнены реестры соцов/кабинетов из истории заявок: %s", stats)
    except Exception as e:
        log.warning("Бэкфилл реестров соцов/кабинетов: %s", e)
        db.rollback()

    try:
        changed = False
        for dept in db.scalars(select(Department)):
            updated = _without_accounting_inputs(dept.rules_json or {})
            if updated is not None:
                dept.rules_json = updated
                changed = True
        for rec in db.scalars(select(MonthRecord)):
            updated = _without_accounting_inputs(rec.rules_json or {})
            if updated is not None:
                rec.rules_json = updated
                changed = True
        if changed:
            db.commit()
            log.info("Обновлены показатели аккаунтинга (убраны расходы/кост, сохранено выполнение заявок)")
    except Exception as e:
        log.warning("Миграция показателей аккаунтинга: %s", e)
        db.rollback()

    if settings.ADMIN_EMAIL and settings.ADMIN_PASSWORD:
        admin = db.scalar(select(User).where(User.email == settings.ADMIN_EMAIL))
        if admin is None:
            db.add(User(email=settings.ADMIN_EMAIL, full_name="Администратор",
                        password_hash=hash_password(settings.ADMIN_PASSWORD), role="admin", status="active"))
            log.info("Создан администратор %s", settings.ADMIN_EMAIL)
        elif admin.role != "admin" or admin.status != "active":
            admin.role, admin.status = "admin", "active"
    else:
        log.warning("ADMIN_EMAIL/ADMIN_PASSWORD не заданы — администратор не создан.")

    if db.scalar(select(Department.id).limit(1)) is None:
        rules = load_template("finance_notion5").model_dump(mode="json")
        dept = Department(slug="finance", name="Финансы", description="Head of Finance",
                          kpi_holder="Даниил", rules_json=rules, rules_version=1)
        db.add(dept)
        db.flush()
        db.add(RuleVersion(department_id=dept.id, version=1, rules_json=rules,
                           reason="Начальная редакция: Notion, 5 блоков, утро 12:00", source="seed"))
        log.info("Создан отдел «Финансы»")
    if settings.FARM_REQUESTS_DEPARTMENT_SLUG:
        linked = db.scalar(select(Department).where(Department.slug == settings.FARM_REQUESTS_DEPARTMENT_SLUG))
        if linked is not None and not linked.request_queue_key:
            linked.request_queue_key = settings.FARM_REQUESTS_QUEUE_KEY
            log.info("Отдел «%s» связан с очередью заявок %s", linked.name, settings.FARM_REQUESTS_QUEUE_KEY)
    farm_dept = db.scalar(
        select(Department).where(
            Department.request_queue_key == settings.FARM_REQUESTS_QUEUE_KEY,
            Department.name.in_(("Фарм Егор", "Фарм (Егор)", "Фарм (ЕГор)")),
        )
    )
    if farm_dept is not None:
        farm_dept.name = "Фарм"
        log.info("Переименован отдел фарминга в «Фарм»")
    db.commit()
