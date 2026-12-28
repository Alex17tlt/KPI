import pytest
import os

# The app refuses to boot without a SECRET_KEY; tests must not require a real .env.
os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef0123456789")
os.environ.setdefault("DATABASE_URL", "sqlite://")   # tests use their own in-memory engines
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")      # tests must not poll a real bot
os.environ.setdefault("SLACK_BOT_TOKEN", "")         # tests must not connect to Slack
os.environ.setdefault("SLACK_APP_TOKEN", "")
os.environ.setdefault("REQUESTS_INVITE_SECRET", "test-requests-invite-secret")


@pytest.fixture(autouse=True)
def _no_live_spend_sheet(monkeypatch):
    """Tests never call Google Sheets unless they explicitly enable and mock it."""
    from app.config import settings
    from app.services import actions
    monkeypatch.setattr(settings, "SPEND_SHEET_AUTO", False)
    monkeypatch.setattr(settings, "SPEND_SHEET_CACHE_SECONDS", 0)
    with actions._spend_cache_lock:
        actions._spend_cache.clear()
    yield
