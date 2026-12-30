import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes", "on"}


def _env_fallback(*names: str, default: str = "") -> str:
    for name in names:
        raw = os.getenv(name)
        if raw is not None and str(raw).strip():
            return str(raw).strip()
    return default


def _farm_queue_key() -> str:
    raw = _env_fallback("FARM_REQUESTS_QUEUE_KEY", "FARM_EGOR_QUEUE_KEY", default="farm_requests") or "farm_requests"
    return "farm_requests" if raw == "farm_egor" else raw


class Settings:
    SECRET_KEY: str = os.getenv("SECRET_KEY", "")
    DATABASE_URL: str = os.getenv("DATABASE_URL", f"sqlite:///{BASE_DIR / 'data' / 'kpi.db'}")
    BASE_URL: str = os.getenv("BASE_URL", "http://localhost:8000").rstrip("/")
    COOKIE_SECURE: bool = _bool("COOKIE_SECURE", False)
    SESSION_MAX_AGE: int = int(os.getenv("SESSION_MAX_AGE", str(14 * 24 * 3600)))

    ADMIN_EMAIL: str = os.getenv("ADMIN_EMAIL", "").strip().lower()
    ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "")
    ALLOWED_EMAIL_DOMAINS: list[str] = [
        d.strip().lower().lstrip("@") for d in os.getenv("ALLOWED_EMAIL_DOMAINS", "").split(",") if d.strip()
    ]

    RESEND_API_KEY: str = os.getenv("RESEND_API_KEY", "")
    EMAIL_FROM: str = os.getenv("EMAIL_FROM", "KPI <kpi@example.com>")

    OPENROUTER_API_KEY: str = os.getenv("OPENROUTER_API_KEY", "")
    LLM_MODEL_TEXT: str = os.getenv("LLM_MODEL_TEXT", "z-ai/glm-5.3")
    LLM_FALLBACK_MODELS: list[str] = [m.strip() for m in os.getenv(
        "LLM_FALLBACK_MODELS", "qwen/qwen3.6-plus,qwen/qwen3.7-plus,z-ai/glm-5.2").split(",") if m.strip()]
    LLM_TIMEOUT: int = int(os.getenv("LLM_TIMEOUT", "90"))
    REQUESTS_ANALYSIS_MODEL: str = "deepseek/deepseek-v4.1-flash-1214"
    REQUESTS_ANALYSIS_TIMEOUT: int = int(os.getenv("REQUESTS_ANALYSIS_TIMEOUT", "180"))

    TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

    FARM_REQUESTS_TELEGRAM_BOT_TOKEN: str = _env_fallback("FARM_REQUESTS_TELEGRAM_BOT_TOKEN", "FARM_EGOR_TELEGRAM_BOT_TOKEN")
    FARM_REQUESTS_OPERATOR_TG_ID: str = _env_fallback("FARM_REQUESTS_OPERATOR_TG_ID", "FARM_EGOR_OPERATOR_TG_ID")
    FARM_OPERATOR_EGOR_TG_ID: str = os.getenv("FARM_OPERATOR_EGOR_TG_ID", "").strip()
    FARM_OPERATOR_SASHA_TG_ID: str = os.getenv("FARM_OPERATOR_SASHA_TG_ID", "").strip()
    FARM_OPERATOR_EGOR_NAME: str = os.getenv("FARM_OPERATOR_EGOR_NAME", "Егор").strip() or "Егор"
    FARM_OPERATOR_SASHA_NAME: str = os.getenv("FARM_OPERATOR_SASHA_NAME", "Саша").strip() or "Саша"
    FARM_REQUESTS_QUEUE_KEY: str = _farm_queue_key()
    FARM_REQUESTS_DEPARTMENT_NAME: str = _env_fallback("FARM_REQUESTS_DEPARTMENT_NAME", "FARM_EGOR_DEPARTMENT_NAME", default="Фарм") or "Фарм"
    FARM_REQUESTS_DEPARTMENT_SLUG: str = _env_fallback("FARM_REQUESTS_DEPARTMENT_SLUG", "FARM_EGOR_DEPARTMENT_SLUG").lower()
    FARM_REQUESTS_COST_CURRENCY: str = _env_fallback("FARM_REQUESTS_COST_CURRENCY", "FARM_EGOR_COST_CURRENCY", default="$") or "$"
    FARM_REQUESTS_UNTAKEN_REMIND_MINUTES: int = int(_env_fallback("FARM_REQUESTS_UNTAKEN_REMIND_MINUTES", "FARM_EGOR_UNTAKEN_REMIND_MINUTES", default="30"))
    FARM_REQUESTS_IN_PROGRESS_REMIND_MINUTES: int = int(_env_fallback("FARM_REQUESTS_IN_PROGRESS_REMIND_MINUTES", "FARM_EGOR_IN_PROGRESS_REMIND_MINUTES", default="120"))
    FARM_REQUESTS_REMIND_REPEAT_MINUTES: int = int(_env_fallback("FARM_REQUESTS_REMIND_REPEAT_MINUTES", "FARM_EGOR_REMIND_REPEAT_MINUTES", default="60"))
    FARM_REQUESTS_REMIND_CHECK_SECONDS: int = int(_env_fallback("FARM_REQUESTS_REMIND_CHECK_SECONDS", "FARM_EGOR_REMIND_CHECK_SECONDS", default="60"))

    # NocoDB Cloud sync for Sasha's ad account registry (push stays off until confirmed).
    NOCODB_BASE_URL: str = os.getenv("NOCODB_BASE_URL", "https://app.nocodb.com").strip().rstrip("/")
    NOCODB_BASE_ID: str = os.getenv("NOCODB_BASE_ID", "p0jg0tl3pwsecd7").strip()
    NOCODB_API_TOKEN: str = os.getenv("NOCODB_API_TOKEN", "").strip()
    NOCODB_AUTH_SCHEME: str = os.getenv("NOCODB_AUTH_SCHEME", "xc-token").strip().lower() or "xc-token"
    NOCODB_TABLE_ID: str = os.getenv("NOCODB_TABLE_ID", "mmzzyjtcr57w56k").strip()
    NOCODB_FIELD_MAP_JSON: str = os.getenv("NOCODB_FIELD_MAP_JSON", "").strip()
    NOCODB_PUSH_ENABLED: bool = _bool("NOCODB_PUSH_ENABLED", False)
    NOCODB_SYNC_INTERVAL_SECONDS: int = int(os.getenv("NOCODB_SYNC_INTERVAL_SECONDS", "300"))

    # eCards external API for pulling net ad spend per card attached to FarmAdAccount rows.
    ECARDS_API_KEY: str = os.getenv("ECARDS_API_KEY", "").strip()
    ECARDS_BASE_URL: str = os.getenv(
        "ECARDS_BASE_URL", "https://ecardsnew.cab/api/modern/api-external/v1"
    ).strip().rstrip("/")
    ECARDS_SYNC_INTERVAL_SECONDS: int = int(os.getenv("ECARDS_SYNC_INTERVAL_SECONDS", "300"))
    # Ad-spend filter rules applied against eCards card-operation merchantInfo (MCC + keywords).
    ECARDS_AD_MCCS: str = os.getenv("ECARDS_AD_MCCS", "7311").strip()
    ECARDS_AD_MERCHANT_KEYWORDS: str = os.getenv(
        "ECARDS_AD_MERCHANT_KEYWORDS",
        "facebk,facebook,meta ads,google ads,tiktok,taboola,outbrain,bing ads,msft ads,snapchat,twitter ads,pinterest ads",
    ).strip()
    ECARDS_NON_AD_KEYWORDS: str = os.getenv(
        "ECARDS_NON_AD_KEYWORDS",
        "openai,chatgpt,gemini,anthropic,claude,cursor,figma,notion,slack,zoom,spotify,netflix,apple com bill,provisioning",
    ).strip()

    SLACK_BOT_TOKEN: str = os.getenv("SLACK_BOT_TOKEN", "").strip()
    SLACK_APP_TOKEN: str = os.getenv("SLACK_APP_TOKEN", "").strip()
    # Invite secret for viewing /requests without a KPI account. Empty disables guest access.
    REQUESTS_INVITE_SECRET: str = os.getenv("ACC_REQUESTS_INVITE_SECRET", "").strip()
    SLACK_RECHECK_OPEN_ON_STARTUP: bool = _bool("SLACK_RECHECK_OPEN_ON_STARTUP", False)
    SLACK_TEAM_ID: str = "T09T15BDACQ"
    SLACK_WORKSPACE_URL: str = "https://seven-group-talk.slack.com"
    SLACK_WORKER_IDS: frozenset[str] = frozenset({"U0CEW4B7SQ0", "U09TJG72TH6"})
    SLACK_REQUEST_PHRASES: list[str] = [
        "бан",
        "выдай",
        "продли",
        "отправь",
        "запроси",
        "ban",
        "селфи",
        "swift",
        "прокси",
        "проксю",
    ]
    SLACK_RESOLUTION_PHRASES: list[str] = [
        # "готово",
        # "сделано",
        # "выдал",
        # "выдала",
        # "заменил",
        # "заменила",
    ]
    SLACK_RESOLUTION_REACTIONS: list[str] = [
        "white_check_mark",
        "heavy_check_mark",
        "eyes"
    ]
    SLACK_LLM_MODEL: str = "deepseek/deepseek-v4.1-flash-1214"
    SLACK_THREAD_CHECK_INTERVAL_SECONDS: int = 1800
    SLACK_THREAD_CHECK_DELAY_SECONDS: int = 1800
    SLACK_BACKFILL_DAYS: int = 12
    SLACK_CHANNEL_IDS: list[str] = []

    SPREADSHEET_CREDS_FILE: str = os.getenv(
        "SPREADSHEET_CREDS_FILE", str(BASE_DIR / "spreadsheet_creds.json"))
    SPEND_SHEET_URL: str = os.getenv("SPEND_SHEET_URL", "").strip()
    SPEND_SHEET_ID: str = os.getenv("SPEND_SHEET_ID", "").strip()
    SPEND_SHEET_TAB: str = os.getenv("SPEND_SHEET_TAB", "").strip()
    SPEND_SHEET_AUTO: bool = _bool("SPEND_SHEET_AUTO", True)
    SPEND_SHEET_CACHE_SECONDS: int = int(os.getenv("SPEND_SHEET_CACHE_SECONDS", "60"))

    TIMEZONE: str = "Europe/Moscow"


settings = Settings()

if len(settings.SECRET_KEY) < 32:
    raise RuntimeError("SECRET_KEY в .env не задан или короче 32 символов.")
