"""On-demand LLM review of buying-request threads for a selected date range."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.engine.calendar import iso, tz, utcnow
from app.llm.client import LLMError, ask
from app.models import AccountRequest, RequestAnalysis
from app.services import slack_requests as sr

# Edit this prompt later; keep the {placeholders} so period and transcript still fill in.
ANALYSIS_PROMPT = """Ты анализируешь заявки аккаунтинга из Slack-чатов баинга.

Период: {range_label} ({date_from} — {date_to}).
Ниже все заявки за этот период из всех чатов, в хронологическом порядке, вместе со всеми ответами в тредах.
У каждой заявки указана ссылка Slack. Если упоминаешь конкретную заявку, поставь рядом её ссылку точно как в переписке.

Найди видимые, существенные проблемы в коммуникации или другие серьезные проблемы в работе с заявками.
Если в каких-то заявках нет подтверждения, это нормально.
Если явных проблем нет, так и напиши. Кратко, без лишних комментариев.

Переписка:
{transcript}
"""


class AnalysisError(RuntimeError):
    pass


def analysis_model() -> str:
    return settings.REQUESTS_ANALYSIS_MODEL or settings.LLM_MODEL_TEXT


def find_analysis(db: Session, date_from: str, date_to: str) -> RequestAnalysis | None:
    return db.scalar(
        select(RequestAnalysis).where(
            RequestAnalysis.date_from == date_from,
            RequestAnalysis.date_to == date_to,
        )
    )


def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=tz(settings.TIMEZONE)).strftime("%d.%m.%Y %H:%M")


def _period_requests(db: Session, date_from: str, date_to: str) -> list[AccountRequest]:
    zone = tz(settings.TIMEZONE)
    start = datetime.fromisoformat(date_from).replace(tzinfo=zone)
    end_exclusive = datetime.fromisoformat(date_to).replace(tzinfo=zone) + timedelta(days=1)
    rows = list(
        db.scalars(
            select(AccountRequest)
            .where(
                AccountRequest.created_at >= start.timestamp(),
                AccountRequest.created_at < end_exclusive.timestamp(),
            )
            .order_by(AccountRequest.created_at, AccountRequest.channel_id, AccountRequest.ts)
        )
    )
    return rows


def build_transcript(db: Session, date_from: str, date_to: str, *, client: Any = None) -> tuple[str, int]:
    """Return a chronological transcript of every request and its thread replies."""
    rows = _period_requests(db, date_from, date_to)
    if not rows:
        return "За выбранный период заявок нет.", 0

    slack = client if client is not None else sr._default_web_client()
    channel_names = sr.resolve_channel_names(slack)
    blocks: list[str] = []
    for req in rows:
        raw_thread = sr.fetch_thread_replies(slack, req.channel_id, req.ts)
        replies = sr._replies_without_parent(raw_thread, req.ts) if raw_thread else []
        names = sr.resolve_user_names(
            sr._thread_user_ids(req.text, replies, req.requester_id)
            | ({req.handler_id} if req.handler_id else set()),
            client=slack,
        )
        channel = channel_names.get(req.channel_id, req.channel_id)
        requester = names.get(req.requester_id, req.requester_id)
        handler = names.get(req.handler_id, req.handler_id) if req.handler_id else "—"
        status = "решено" if req.resolved_at is not None else "в работе"
        slack_url = sr.slack_message_url(req.channel_id, req.ts)
        lines = [
            f"=== {_fmt_ts(req.created_at)} · {channel} · автор {requester} · сотрудник {handler} · {status} · {slack_url} ===",
            sr._format_thread(req.text, replies, requester_id=req.requester_id, client=slack),
        ]
        if req.resolved_at is None and req.open_reason:
            lines.append(f"[система] Не решено: {req.open_reason}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks), len(rows)


def build_prompt(*, range_label: str, date_from: str, date_to: str, transcript: str) -> str:
    return ANALYSIS_PROMPT.format(
        range_label=range_label,
        date_from=date_from,
        date_to=date_to,
        transcript=transcript,
    )


def run_analysis(
    db: Session,
    *,
    date_from: str,
    date_to: str,
    range_label: str,
    user_id: int | None,
    force: bool = False,
    client: Any = None,
) -> RequestAnalysis:
    existing = find_analysis(db, date_from, date_to)
    if existing is not None and not force:
        return existing

    transcript, request_count = build_transcript(db, date_from, date_to, client=client)
    if request_count == 0:
        result_text = "За выбранный период заявок нет, анализировать нечего."
        model = ""
    else:
        prompt = build_prompt(
            range_label=range_label,
            date_from=date_from,
            date_to=date_to,
            transcript=transcript,
        )
        model = analysis_model()
        try:
            result_text = ask(
                prompt,
                model=model,
                timeout=settings.REQUESTS_ANALYSIS_TIMEOUT,
            ).strip()
        except LLMError as e:
            raise AnalysisError(str(e)) from e
        if not result_text:
            raise AnalysisError("Модель вернула пустой анализ.")

    stamp = iso(utcnow())
    if existing is None:
        existing = RequestAnalysis(
            date_from=date_from,
            date_to=date_to,
            range_label=range_label,
            result_text=result_text,
            model=model,
            request_count=request_count,
            created_at=stamp,
            created_by=user_id,
        )
        db.add(existing)
    else:
        existing.range_label = range_label
        existing.result_text = result_text
        existing.model = model
        existing.request_count = request_count
        existing.created_at = stamp
        existing.created_by = user_id
    db.commit()
    db.refresh(existing)
    return existing
