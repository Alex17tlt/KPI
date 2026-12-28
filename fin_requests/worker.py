"""Durable background outbox processor and postpone-reminder scanner."""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from sqlalchemy import select

from fin_requests.config import settings
from fin_requests.db import SessionLocal
from fin_requests.models import FinOutbox, FinRequest
from fin_requests.service import (
    enqueue_due_postpone_reminders,
    enqueue_outbox,
    next_retry_iso,
)
from fin_requests.validation import utcnow_iso

log = logging.getLogger("fin.worker")


def process_outbox_once(
    *,
    sheets_client: Any | None = None,
    tg_adapter: Any | None = None,
    slack_adapter: Any | None = None,
    session_factory: Callable = SessionLocal,
    limit: int = 25,
) -> int:
    """Process due pending outbox jobs. Returns count of successfully completed jobs."""
    now = utcnow_iso()
    done_count = 0

    with session_factory() as db:
        jobs = list(
            db.scalars(
                select(FinOutbox)
                .where(FinOutbox.status == "pending", FinOutbox.next_run_at <= now)
                .order_by(FinOutbox.id.asc())
                .limit(limit)
            )
        )
        for job in jobs:
            try:
                _execute_job(
                    db,
                    job,
                    sheets_client=sheets_client,
                    tg_adapter=tg_adapter,
                    slack_adapter=slack_adapter,
                )
                job.status = "done"
                job.last_error = ""
                job.updated_at = utcnow_iso()
                db.commit()
                done_count += 1
            except Exception as exc:
                db.rollback()
                # Re-load job after rollback
                fresh_job = db.get(FinOutbox, job.id)
                if fresh_job is None:
                    continue
                fresh_job.attempts += 1
                err_text = str(exc)[:500]
                fresh_job.last_error = err_text
                fresh_job.updated_at = utcnow_iso()
                if fresh_job.attempts >= settings.outbox_max_attempts:
                    fresh_job.status = "failed"
                else:
                    fresh_job.next_run_at = next_retry_iso(fresh_job.attempts)

                if fresh_job.request_id and fresh_job.kind == "sheet_sync":
                    req = db.get(FinRequest, fresh_job.request_id)
                    if req is not None:
                        req.sheet_last_error = err_text

                if (
                    not fresh_job.alerted
                    and fresh_job.kind != "alert_admins"
                    and fresh_job.attempts >= settings.outbox_alert_after_attempts
                ):
                    fresh_job.alerted = True
                    enqueue_outbox(
                        db,
                        "alert_admins",
                        request_id=fresh_job.request_id,
                        payload={
                            "title": "⚠️ Ошибка синхронизации / доставки",
                            "details": (
                                f"Задача: {fresh_job.kind}\n"
                                f"Попытка: {fresh_job.attempts}\n"
                                f"Причина: {err_text}"
                            ),
                        },
                        dedup_key=f"alert_job:{fresh_job.id}",
                    )
                db.commit()
                log.warning(
                    "Outbox job id=%s kind=%s req=%s failed (attempt %s): %s",
                    fresh_job.id,
                    fresh_job.kind,
                    fresh_job.request_id,
                    fresh_job.attempts,
                    err_text,
                )
    return done_count


def _execute_job(
    db: Any,
    job: FinOutbox,
    *,
    sheets_client: Any | None,
    tg_adapter: Any | None,
    slack_adapter: Any | None,
) -> None:
    kind = job.kind
    req = db.get(FinRequest, job.request_id) if job.request_id else None

    if kind == "sheet_sync":
        if req is None:
            return
        if not settings.sheet_enabled:
            log.warning("Skipping sheet_sync for %s because FIN_SHEET_ENABLED is false", req.id)
            return
        if sheets_client is None:
            raise RuntimeError("Google Sheets adapter is not initialized.")
        sheets_client.sync_request(req)
        req.sheet_synced_version = max(req.sheet_synced_version, req.version)
        req.sheet_last_error = ""
        return

    if kind == "notify_fin_new":
        if req is None or tg_adapter is None:
            return
        tg_adapter.send_new_request_to_fin(db, req)
        return

    if kind == "notify_fin_edited":
        if req is None or tg_adapter is None:
            return
        tg_adapter.send_request_edited_to_fin(db, req, job.payload_json)
        return

    if kind == "refresh_cards":
        if req is None:
            return
        if tg_adapter is not None:
            tg_adapter.refresh_request_cards(db, req)
        if slack_adapter is not None:
            slack_adapter.refresh_request_cards(db, req)
        return

    if kind == "notify_requester_status":
        if req is None:
            return
        _deliver_to_requester(db, req, "status", job.payload_json, tg_adapter, slack_adapter)
        return

    if kind == "notify_requester_completed":
        if req is None:
            return
        _deliver_to_requester(db, req, "completed", job.payload_json, tg_adapter, slack_adapter)
        return

    if kind == "notify_requester_canceled":
        if req is None:
            return
        _deliver_to_requester(db, req, "canceled", job.payload_json, tg_adapter, slack_adapter)
        return

    if kind == "notify_fin_postpone_due":
        if req is None or tg_adapter is None:
            return
        tg_adapter.send_postpone_reminder(db, req)
        return

    if kind == "alert_admins":
        if tg_adapter is None:
            return
        title = job.payload_json.get("title") or "⚠️ Системное оповещение"
        details = job.payload_json.get("details") or ""
        tg_adapter.send_admin_alert(db, title=title, req=req, details=details)
        return

    log.warning("Unknown outbox job kind=%s id=%s", kind, job.id)


def _deliver_to_requester(
    db: Any,
    req: FinRequest,
    event_kind: str,
    payload: dict[str, Any],
    tg_adapter: Any | None,
    slack_adapter: Any | None,
) -> None:
    if req.source_platform == "telegram":
        if tg_adapter is None:
            raise RuntimeError("Telegram adapter is not initialized.")
        tg_adapter.notify_requester(db, req, event_kind, payload)
    elif req.source_platform == "slack":
        if slack_adapter is None:
            raise RuntimeError("Slack adapter is not initialized.")
        slack_adapter.notify_requester(db, req, event_kind, payload)
    else:
        raise RuntimeError(f"Unsupported source platform: {req.source_platform}")


class BackgroundWorker:
    """Runs outbox retries and postpone reminders on a single daemon thread."""

    def __init__(
        self,
        *,
        sheets_client: Any | None = None,
        tg_adapter: Any | None = None,
        slack_adapter: Any | None = None,
    ) -> None:
        self.sheets_client = sheets_client
        self.tg_adapter = tg_adapter
        self.slack_adapter = slack_adapter
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="fin-worker", daemon=True)
        self._thread.start()
        log.info("Background worker started")

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _run(self) -> None:
        next_reminder_at = 0.0
        import time

        while not self._stop.is_set():
            try:
                process_outbox_once(
                    sheets_client=self.sheets_client,
                    tg_adapter=self.tg_adapter,
                    slack_adapter=self.slack_adapter,
                )
            except Exception:
                log.exception("Outbox cycle crashed")

            now = time.monotonic()
            if now >= next_reminder_at:
                try:
                    with SessionLocal() as db:
                        enqueue_due_postpone_reminders(db)
                except Exception:
                    log.exception("Postpone reminder scan failed")
                next_reminder_at = now + max(10, settings.reminder_interval_seconds)

            self._stop.wait(timeout=max(1, settings.sync_interval_seconds))
