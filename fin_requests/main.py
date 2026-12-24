"""Entrypoint for the standalone Financial Requests bot service."""
from __future__ import annotations

import logging
import signal
import sys

from fin_requests.adapters.sheets import GoogleSheetsClient
from fin_requests.adapters.slack import SlackFinAdapter
from fin_requests.adapters.telegram import TelegramFinAdapter
from fin_requests.config import settings
from fin_requests.db import SessionLocal, init_db
from fin_requests.seed import seed_initial_data
from fin_requests.worker import BackgroundWorker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("fin.main")


def main() -> None:
    log.info("Initializing FIN Requests database: %s", settings.database_url)
    init_db()
    with SessionLocal() as db:
        seed_initial_data(db)

    sheets_client = GoogleSheetsClient()
    log.info(
        "Google Sheets sync: enabled=%s configured=%s",
        settings.sheet_enabled,
        sheets_client.is_configured(),
    )
    tg_adapter = TelegramFinAdapter()
    slack_adapter = SlackFinAdapter()
    worker = BackgroundWorker(
        sheets_client=sheets_client,
        tg_adapter=tg_adapter,
        slack_adapter=slack_adapter,
    )

    def _shutdown(_signum=None, _frame=None):
        log.info("Shutting down FIN Requests service...")
        tg_adapter.stop()
        slack_adapter.stop()
        worker.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    worker.start()
    slack_adapter.start()

    if tg_adapter.enabled():
        try:
            tg_adapter.start_polling()
        finally:
            slack_adapter.stop()
            worker.stop()
    else:
        log.warning("FIN_TG_BOT_TOKEN is empty; running background worker / Slack only. Press Ctrl+C to stop.")
        signal.pause() if hasattr(signal, "pause") else threading_wait(worker)


def threading_wait(worker: BackgroundWorker) -> None:
    import time

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        worker.stop()


if __name__ == "__main__":
    main()
