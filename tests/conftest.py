import os

# The app refuses to boot without a SECRET_KEY; tests must not require a real .env.
os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef0123456789")
os.environ.setdefault("DATABASE_URL", "sqlite://")   # tests use their own in-memory engines
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")      # tests must not poll a real bot
