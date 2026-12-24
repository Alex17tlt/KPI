from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")
load_dotenv(Path(__file__).resolve().parent / ".env", override=False)


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    return int(raw.strip())


def _csv(name: str) -> tuple[str, ...]:
    raw = os.getenv(name, "")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


@dataclass
class FinSettings:
    # Database (separate SQLite DB until merged into data/kpi.db)
    database_url: str = field(
        default_factory=lambda: os.getenv(
            "FIN_DATABASE_URL",
            f"sqlite:///{REPO_ROOT / 'data' / 'fin_requests.db'}",
        ).strip()
    )
    timezone: str = field(
        default_factory=lambda: os.getenv("FIN_TIMEZONE", "Europe/Moscow").strip()
    )

    # Separate Telegram bot token (MUST differ from KPI's TELEGRAM_BOT_TOKEN!)
    tg_bot_token: str = field(
        default_factory=lambda: os.getenv("FIN_TG_BOT_TOKEN", "").strip()
    )
    # Initial main admin Telegram user IDs (comma-separated integers)
    admin_tg_ids: tuple[str, ...] = field(
        default_factory=lambda: _csv("FIN_ADMIN_TG_IDS")
    )
    # Optional initial CFO Telegram user IDs (same permissions as admin)
    cfo_tg_ids: tuple[str, ...] = field(
        default_factory=lambda: _csv("FIN_CFO_TG_IDS")
    )
    # Finance department worker Telegram user IDs (comma-separated)
    worker_tg_ids: tuple[str, ...] = field(
        default_factory=lambda: _csv("FIN_WORKER_TG_IDS")
    )
    # Finance department worker Slack user IDs (comma-separated)
    worker_slack_ids: tuple[str, ...] = field(
        default_factory=lambda: _csv("FIN_WORKER_SLACK_IDS")
    )

    # Separate Slack app tokens (MUST differ from KPI's SLACK_BOT_TOKEN / SLACK_APP_TOKEN!)
    slack_bot_token: str = field(
        default_factory=lambda: os.getenv("FIN_SLACK_BOT_TOKEN", "").strip()
    )
    slack_app_token: str = field(
        default_factory=lambda: os.getenv("FIN_SLACK_APP_TOKEN", "").strip()
    )
    slack_team_id: str = field(
        default_factory=lambda: os.getenv("FIN_SLACK_TEAM_ID", "").strip()
    )

    # Google Sheets (reuses service account json, points to separate FIN spreadsheet)
    spreadsheet_creds_file: str = field(
        default_factory=lambda: os.getenv(
            "FIN_SPREADSHEET_CREDS_FILE",
            os.getenv("SPREADSHEET_CREDS_FILE", str(REPO_ROOT / "spreadsheet_creds.json")),
        ).strip()
    )
    sheet_url: str = field(
        default_factory=lambda: os.getenv("FIN_SHEET_URL", "").strip()
    )
    sheet_id: str = field(
        default_factory=lambda: os.getenv("FIN_SHEET_ID", "").strip()
    )
    sheet_enabled: bool = field(
        default_factory=lambda: _bool("FIN_SHEET_ENABLED", True)
    )

    # Background worker tuning
    sync_interval_seconds: int = field(
        default_factory=lambda: _int("FIN_SYNC_INTERVAL_SECONDS", 5)
    )
    reminder_interval_seconds: int = field(
        default_factory=lambda: _int("FIN_REMINDER_INTERVAL_SECONDS", 60)
    )
    outbox_max_attempts: int = field(
        default_factory=lambda: _int("FIN_OUTBOX_MAX_ATTEMPTS", 10)
    )
    outbox_alert_after_attempts: int = field(
        default_factory=lambda: _int("FIN_OUTBOX_ALERT_AFTER_ATTEMPTS", 3)
    )

    # Starter dictionaries (seeded ONLY when tables are empty; fully editable in TG admin)
    seed_starter_dicts: bool = field(
        default_factory=lambda: _bool("FIN_SEED_STARTER_DICTS", True)
    )
    # Request ID prefix (e.g. FIN-0001)
    request_id_prefix: str = field(
        default_factory=lambda: os.getenv("FIN_REQUEST_ID_PREFIX", "FIN").strip() or "FIN"
    )
    # Log redaction & file directory for optional completion proofs
    upload_dir: Path = field(
        default_factory=lambda: Path(
            os.getenv("FIN_UPLOAD_DIR", str(REPO_ROOT / "data" / "fin_uploads"))
        )
    )


settings = FinSettings()
