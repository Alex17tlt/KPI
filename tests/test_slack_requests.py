"""Unit tests for the Slack account requests tracker service."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base
from app.llm.client import LLMError
from app.models import AccountRequest, SlackChannelSync
from app.services import slack_requests as sr

WORKER_1 = "U_WORKER_1"
WORKER_2 = "U_WORKER_2"
BUYER_1 = "U_BUYER_1"
BUYER_2 = "U_BUYER_2"
CHAN_1 = "C_GROUP_1"
CHAN_2 = "C_GROUP_2"


class FakeSlackClient:
    def __init__(
        self,
        threads: dict[tuple[str, str], list[dict]] | None = None,
        *,
        channels: list[dict] | None = None,
        histories: dict[str, list[dict]] | None = None,
        fail_history_channels: set[str] | None = None,
    ):
        self.threads = threads or {}
        self.channels = channels or []
        self.histories = histories or {}
        self.fail_history_channels = fail_history_channels or set()
        self.calls: list[dict] = []
        self.history_calls: list[dict] = []
        self.list_calls = 0

    def conversations_list(self, types: str = "", exclude_archived: bool = True, limit: int = 200, cursor=None):
        self.list_calls += 1
        return {"channels": list(self.channels), "response_metadata": {"next_cursor": ""}}

    def conversations_history(
        self,
        channel: str,
        oldest: str = "0",
        latest: str | None = None,
        inclusive: bool = False,
        limit: int = 200,
        cursor=None,
    ):
        self.history_calls.append({
            "channel": channel, "oldest": oldest, "latest": latest,
            "inclusive": inclusive, "limit": limit,
        })
        if channel in self.fail_history_channels:
            raise RuntimeError("slack api error")
        oldest_f = float(oldest)
        latest_f = float(latest) if latest is not None else None
        msgs = []
        for m in self.histories.get(channel, []):
            ts = float(m["ts"])
            if inclusive:
                if ts < oldest_f:
                    continue
                if latest_f is not None and ts > latest_f:
                    continue
            else:
                if ts <= oldest_f:
                    continue
                if latest_f is not None and ts >= latest_f:
                    continue
            msgs.append(m)
        # Slack returns newest first
        msgs.sort(key=lambda m: float(m["ts"]), reverse=True)
        return {"messages": msgs[:limit], "has_more": False}

    def conversations_replies(self, channel: str, ts: str, limit: int = 100, inclusive: bool = True, cursor=None):
        self.calls.append({"channel": channel, "ts": ts, "limit": limit, "inclusive": inclusive, "cursor": cursor})
        msgs = list(self.threads.get((channel, ts), []))
        if limit == 1:
            return {"messages": msgs[:1], "has_more": False}
        # Simple pagination support for testing cursors when limit is respected
        if cursor == "page2":
            return {"messages": msgs[1:], "has_more": False}
        return {"messages": msgs, "has_more": False}


@pytest.fixture()
def db():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    maker = sessionmaker(bind=eng)
    s = maker()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(autouse=True)
def _slack_cfg(monkeypatch):
    monkeypatch.setattr(settings, "SLACK_WORKER_IDS", frozenset({WORKER_1, WORKER_2}))
    monkeypatch.setattr(settings, "SLACK_REQUEST_PHRASES", ["бан", "прокси", "swift"])
    monkeypatch.setattr(settings, "SLACK_RESOLUTION_PHRASES", ["готово", "сделано", "выдал"])
    monkeypatch.setattr(settings, "SLACK_BACKFILL_DAYS", 30)
    monkeypatch.setattr(settings, "SLACK_CHANNEL_IDS", [])


def _msg_event(channel: str, ts: str, user: str, text: str, *, thread_ts: str | None = None,
               channel_type: str = "group", bot_id: str | None = None, subtype: str | None = None) -> dict:
    payload: dict = {"type": "message", "channel": channel, "channel_type": channel_type}
    body: dict = {"user": user, "ts": ts, "text": text}
    if thread_ts is not None:
        body["thread_ts"] = thread_ts
    if bot_id is not None:
        body["bot_id"] = bot_id
    if subtype == "message_changed":
        payload["subtype"] = "message_changed"
        payload["message"] = body
    else:
        if subtype is not None:
            payload["subtype"] = subtype
        payload.update(body)
    return payload


def _no_llm(monkeypatch):
    calls: list[str] = []

    def fail(prompt, **kw):
        calls.append(prompt)
        raise AssertionError("LLM should not have been called")

    def fail_json(*a, **kw):
        raise AssertionError("LLM JSON should not have been called")

    monkeypatch.setattr(sr, "ask", fail)
    monkeypatch.setattr(sr, "call_json", fail_json)
    return calls


def _patch_resolution(monkeypatch, answers):
    """Feed successive ThreadResolution verdicts. `answers` is an iterable of (resolved, reason)."""
    prompts: list[str] = []
    verdicts = iter(answers)

    def fake_call_json(messages, schema, **kw):
        prompts.append(messages[0]["content"])
        resolved, reason = next(verdicts)
        return schema(resolved=resolved, reason=reason)

    monkeypatch.setattr(sr, "call_json", fake_call_json)
    return prompts


# ── Top-level messages ───────────────────────────────────────────────────────

def test_phrase_match_saves_without_llm(db, monkeypatch):
    _no_llm(monkeypatch)
    ev = _msg_event(CHAN_1, "1700000001.000100", BUYER_1, "Замените Прокси на аккаунте")
    assert sr.handle_message(ev, db=db) == "saved"

    row = db.get(AccountRequest, (CHAN_1, "1700000001.000100"))
    assert row is not None
    assert row.requester_id == BUYER_1
    assert row.created_at == pytest.approx(1700000001.0001)
    assert row.resolved_at is None


def test_llm_fallback_for_top_level_request(db, monkeypatch):
    answers = iter(["Yes", "no"])
    prompts: list[str] = []

    def fake_ask(prompt, **kw):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr(sr, "ask", fake_ask)

    assert sr.handle_message(_msg_event(CHAN_1, "1700000010.000000", BUYER_1, "Нужен новый пиксель"), db=db) == "saved"
    assert sr.handle_message(_msg_event(CHAN_1, "1700000020.000000", BUYER_1, "Какой у нас статус?"), db=db) == "not_request"
    assert len(prompts) == 2
    assert db.get(AccountRequest, (CHAN_1, "1700000010.000000")) is not None
    assert db.get(AccountRequest, (CHAN_1, "1700000020.000000")) is None


def test_llm_error_skips_safely(db, monkeypatch):
    monkeypatch.setattr(sr, "ask", lambda *a, **kw: (_ for _ in ()).throw(LLMError("down")))
    assert sr.handle_message(_msg_event(CHAN_1, "1700000030.000000", BUYER_1, "Нужен новый пиксель"), db=db) == "not_request"
    assert db.get(AccountRequest, (CHAN_1, "1700000030.000000")) is None


def test_ignores_workers_dms_bots_and_subtypes(db, monkeypatch):
    _no_llm(monkeypatch)
    assert sr.handle_message(_msg_event(CHAN_1, "1700000040.0", WORKER_1, "бан аккаунта"), db=db) == "ignored"
    assert sr.handle_message(_msg_event(CHAN_1, "1700000041.0", BUYER_1, "бан", channel_type="im"), db=db) == "ignored"
    assert sr.handle_message(_msg_event(CHAN_1, "1700000042.0", BUYER_1, "бан", channel_type="mpim"), db=db) == "ignored"
    assert sr.handle_message(_msg_event(CHAN_1, "1700000043.0", BUYER_1, "бан", bot_id="B123"), db=db) == "ignored"
    assert sr.handle_message(_msg_event(CHAN_1, "1700000044.0", BUYER_1, "бан", subtype="message_deleted"), db=db) == "ignored"
    assert sr.handle_message(_msg_event(CHAN_1, "1700000045.0", BUYER_1, "   "), db=db) == "ignored"
    assert list(db.scalars(select(AccountRequest))) == []


def test_duplicate_and_message_changed_do_not_duplicate_or_recall_llm(db, monkeypatch):
    calls = []

    def fake_ask(prompt, **kw):
        calls.append(prompt)
        return "yes"

    monkeypatch.setattr(sr, "ask", fake_ask)

    ts = "1700000050.000000"
    assert sr.handle_message(_msg_event(CHAN_1, ts, BUYER_1, "Сделайте пиксель"), db=db) == "saved"
    assert sr.handle_message(_msg_event(CHAN_1, ts, BUYER_1, "Сделайте пиксель"), db=db) == "already_exists"
    assert sr.handle_message(
        _msg_event(CHAN_1, ts, BUYER_1, "Сделайте пиксель срочно", subtype="message_changed"),
        db=db,
    ) == "updated"
    assert len(calls) == 1
    assert db.get(AccountRequest, (CHAN_1, ts)).text == "Сделайте пиксель срочно"


# ── Thread replies & resolution ──────────────────────────────────────────────

def test_non_worker_thread_reply_never_creates_or_resolves_request(db, monkeypatch):
    _no_llm(monkeypatch)
    parent_ts = "1700000100.000000"
    sr.handle_message(_msg_event(CHAN_1, parent_ts, BUYER_1, "Нужен прокси"), db=db)

    reply = _msg_event(CHAN_1, "1700000110.000000", BUYER_2, "готово, и ещё бан нужен", thread_ts=parent_ts)
    assert sr.handle_message(reply, db=db) == "ignored"

    rows = list(db.scalars(select(AccountRequest)))
    assert len(rows) == 1
    assert rows[0].resolved_at is None
    assert rows[0].first_response_at is None


def test_requester_thanks_after_worker_reply_resolves_with_full_thread(db, monkeypatch):
    parent_ts = "1700000350.000000"
    sr.handle_message(_msg_event(CHAN_1, parent_ts, BUYER_1, "Нужен прокси"), db=db)

    worker_reply = {"user": WORKER_1, "ts": "1700000360.000000", "text": "https://example.com/new-proxy"}
    thanks = {"user": BUYER_1, "ts": "1700000370.000000", "text": "Спасибо"}
    client = FakeSlackClient({
        (CHAN_1, parent_ts): [
            {"user": BUYER_1, "ts": parent_ts, "text": "Нужен прокси"},
            worker_reply,
        ]
    })
    prompts = _patch_resolution(monkeypatch, [
        (False, "Сотрудник только прислал ссылку, подтверждения ещё нет"),
        (True, "Заявитель подтвердил получение ссылки"),
    ])

    assert sr.handle_message(
        _msg_event(CHAN_1, worker_reply["ts"], WORKER_1, worker_reply["text"], thread_ts=parent_ts),
        client=client, db=db,
    ) == "first_response"

    client.threads[(CHAN_1, parent_ts)] = [
        {"user": BUYER_1, "ts": parent_ts, "text": "Нужен прокси"},
        worker_reply,
        thanks,
    ]
    assert sr.handle_message(
        _msg_event(CHAN_1, thanks["ts"], BUYER_1, thanks["text"], thread_ts=parent_ts),
        client=client, db=db,
    ) == "resolved"
    assert "[worker] https://example.com/new-proxy" in prompts[1]
    assert "[requester] Спасибо" in prompts[1]

    row = db.get(AccountRequest, (CHAN_1, parent_ts))
    assert row.first_response_at == pytest.approx(1700000360.0)
    assert row.resolved_at == pytest.approx(1700000370.0)
    assert row.handler_id == WORKER_1
    assert row.resolved_by == "llm"
    assert row.open_reason is None


def test_worker_reply_phrase_resolves_without_history_or_llm(db, monkeypatch):
    _no_llm(monkeypatch)
    client = FakeSlackClient()
    parent_ts = "1700000200.000000"
    sr.handle_message(_msg_event(CHAN_1, parent_ts, BUYER_1, "Нужен прокси"), db=db)

    reply = _msg_event(CHAN_1, "1700000260.000000", WORKER_1, "Готово, заменил", thread_ts=parent_ts)
    assert sr.handle_message(reply, client=client, db=db) == "resolved"
    # Parent is fetched first to look for a check mark; phrase match still skips the full thread.
    assert client.calls == [{"channel": CHAN_1, "ts": parent_ts, "limit": 1, "inclusive": True, "cursor": None}]

    row = db.get(AccountRequest, (CHAN_1, parent_ts))
    assert row.first_response_at == pytest.approx(1700000260.0)
    assert row.resolved_at == pytest.approx(1700000260.0)
    assert row.handler_id == WORKER_1
    assert row.resolved_by == "phrase"

    # Subsequent reply on resolved request is ignored
    follow_up = _msg_event(CHAN_1, "1700000300.000000", WORKER_2, "ещё раз проверил", thread_ts=parent_ts)
    assert sr.handle_message(follow_up, client=client, db=db) == "ignored"


def test_worker_reply_llm_fallback_checks_full_thread(db, monkeypatch):
    parent_ts = "1700000400.000000"
    sr.handle_message(_msg_event(CHAN_1, parent_ts, BUYER_1, "Нужен прокси"), db=db)

    r1 = {"user": WORKER_1, "ts": "1700000460.000000", "text": "смотрю сейчас"}
    r2 = {"user": BUYER_1, "ts": "1700000490.000000", "text": "ок, жду"}
    r3 = {"user": WORKER_2, "ts": "1700000520.000000", "text": "поднял новый, проверь"}

    client = FakeSlackClient({
        (CHAN_1, parent_ts): [{"user": BUYER_1, "ts": parent_ts, "text": "Нужен прокси"}, r1]
    })
    prompts = _patch_resolution(monkeypatch, [
        (False, "Сотрудник только смотрит заявку"),
        (True, "Сотрудник поднял новый доступ"),
    ])

    # First worker reply: LLM says no -> sets first_response_at, stays open
    assert sr.handle_message(
        _msg_event(CHAN_1, r1["ts"], WORKER_1, r1["text"], thread_ts=parent_ts),
        client=client, db=db,
    ) == "first_response"
    row = db.get(AccountRequest, (CHAN_1, parent_ts))
    assert row.first_response_at == pytest.approx(1700000460.0)
    assert row.resolved_at is None
    assert row.handler_id == WORKER_1
    assert row.open_reason == "Сотрудник только смотрит заявку"

    # Second worker reply: LLM gets full transcript and resolves
    client.threads[(CHAN_1, parent_ts)] = [
        {"user": BUYER_1, "ts": parent_ts, "text": "Нужен прокси"}, r1, r2, r3
    ]
    assert sr.handle_message(
        _msg_event(CHAN_1, r3["ts"], WORKER_2, r3["text"], thread_ts=parent_ts),
        client=client, db=db,
    ) == "resolved"
    assert "[requester] Нужен прокси" in prompts[1]
    assert "[worker] смотрю сейчас" in prompts[1]
    assert "[worker] поднял новый, проверь" in prompts[1]

    row = db.get(AccountRequest, (CHAN_1, parent_ts))
    assert row.first_response_at == pytest.approx(1700000460.0)
    assert row.resolved_at == pytest.approx(1700000520.0)
    assert row.handler_id == WORKER_2
    assert row.resolved_by == "llm"
    assert row.open_reason is None


def test_backfills_missing_parent_message_on_worker_reply(db, monkeypatch):
    _no_llm(monkeypatch)
    now_ts = datetime.now(timezone.utc).timestamp()
    parent_ts = f"{now_ts - 60:.6f}"
    reply_ts = f"{now_ts:.6f}"

    client = FakeSlackClient({
        (CHAN_1, parent_ts): [{"user": BUYER_1, "ts": parent_ts, "text": "Нужен бан"}]
    })
    assert sr.handle_message(
        _msg_event(CHAN_1, reply_ts, WORKER_1, "готово", thread_ts=parent_ts),
        client=client, db=db,
    ) == "resolved"
    assert db.get(AccountRequest, (CHAN_1, parent_ts)) is not None

    # Non-request parent is ignored
    other_ts = f"{now_ts - 120:.6f}"
    client.threads[(CHAN_1, other_ts)] = [{"user": BUYER_1, "ts": other_ts, "text": "Привет!"}]
    monkeypatch.setattr(sr, "ask", lambda *a, **kw: "no")
    monkeypatch.setattr(sr, "call_json", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no resolution")))
    assert sr.handle_message(
        _msg_event(CHAN_1, reply_ts, WORKER_1, "готово", thread_ts=other_ts),
        client=client, db=db,
    ) == "ignored"
    assert db.get(AccountRequest, (CHAN_1, other_ts)) is None


# ── Catch-up, retention, and stats ───────────────────────────────────────────

def test_catch_up_open_requests_resolves_missed_replies(db, monkeypatch):
    _no_llm(monkeypatch)
    p1 = "1700001000.000000"
    p2 = "1700001100.000000"
    sr.handle_message(_msg_event(CHAN_1, p1, BUYER_1, "Нужен прокси"), db=db)
    sr.handle_message(_msg_event(CHAN_1, p2, BUYER_1, "Нужен бан"), db=db)

    client = FakeSlackClient({
        (CHAN_1, p1): [
            {"user": BUYER_1, "ts": p1, "text": "Нужен прокси"},
            {"user": WORKER_1, "ts": "1700001050.000000", "text": "смотрю"},
            {"user": WORKER_2, "ts": "1700001120.000000", "text": "готово"},
        ],
        (CHAN_1, p2): [
            {"user": BUYER_1, "ts": p2, "text": "Нужен бан"},
            {"user": WORKER_1, "ts": "1700001150.000000", "text": "уточняю"},
        ],
    })
    _patch_resolution(monkeypatch, [(False, "Сотрудник только уточняет детали")])

    assert sr.catch_up_open_requests(client, db=db) == 1
    r1 = db.get(AccountRequest, (CHAN_1, p1))
    assert r1.first_response_at == pytest.approx(1700001050.0)
    assert r1.resolved_at == pytest.approx(1700001120.0)
    assert r1.handler_id == WORKER_2
    assert r1.resolved_by == "phrase"

    r2 = db.get(AccountRequest, (CHAN_1, p2))
    assert r2.first_response_at == pytest.approx(1700001150.0)
    assert r2.resolved_at is None
    assert r2.open_reason == "Сотрудник только уточняет детали"


def test_catch_up_resolves_when_requester_thanks_after_worker_link(db, monkeypatch):
    parent_ts = "1700001200.000000"
    sr.handle_message(_msg_event(CHAN_1, parent_ts, BUYER_1, "Нужен прокси"), db=db)

    worker_reply = {"user": WORKER_1, "ts": "1700001210.000000", "text": "https://example.com/new-proxy"}
    thanks = {"user": BUYER_1, "ts": "1700001220.000000", "text": "Спасибо"}
    client = FakeSlackClient({
        (CHAN_1, parent_ts): [
            {"user": BUYER_1, "ts": parent_ts, "text": "Нужен прокси"},
            worker_reply,
        ],
    })
    _patch_resolution(monkeypatch, [(False, "Сотрудник только прислал ссылку")])
    assert sr.handle_message(
        _msg_event(CHAN_1, worker_reply["ts"], WORKER_1, worker_reply["text"], thread_ts=parent_ts),
        client=client, db=db,
    ) == "first_response"

    client.threads[(CHAN_1, parent_ts)].append(thanks)
    prompts = _patch_resolution(monkeypatch, [(True, "Заявитель подтвердил получение ссылки")])

    assert sr.catch_up_open_requests(client, db=db) == 1
    assert "[worker] https://example.com/new-proxy" in prompts[0]
    assert "[requester] Спасибо" in prompts[0]

    row = db.get(AccountRequest, (CHAN_1, parent_ts))
    assert row.first_response_at == pytest.approx(1700001210.0)
    assert row.resolved_at == pytest.approx(1700001220.0)
    assert row.handler_id == WORKER_1
    assert row.resolved_by == "llm"


def test_prune_old_requests_drops_anything_outside_backfill_window(db):
    now = 1_800_000_000.0
    old_ts = now - 40 * 86400
    recent_ts = now - 10 * 86400

    db.add_all([
        AccountRequest(channel_id=CHAN_1, ts="1", requester_id=BUYER_1, text="old resolved",
                       created_at=old_ts - 100, resolved_at=old_ts, resolved_by="phrase"),
        AccountRequest(channel_id=CHAN_1, ts="2", requester_id=BUYER_1, text="old open",
                       created_at=old_ts - 100, resolved_at=None),
        AccountRequest(channel_id=CHAN_1, ts="3", requester_id=BUYER_1, text="recent resolved",
                       created_at=recent_ts - 100, resolved_at=recent_ts, resolved_by="llm"),
        AccountRequest(channel_id=CHAN_1, ts="4", requester_id=BUYER_1, text="recent open",
                       created_at=recent_ts, resolved_at=None),
    ])
    db.commit()

    assert sr.prune_old_requests(db, retention_days=30, now=now) == 2
    remaining = {r.ts for r in db.scalars(select(AccountRequest))}
    assert remaining == {"3", "4"}


def test_backfill_prunes_requests_older_than_window(db, monkeypatch):
    _no_llm(monkeypatch)
    now = 1_800_000_000.0
    old_ts = f"{now - 40 * 86400:.6f}"
    recent_ts = f"{now - 2 * 86400:.6f}"
    db.add_all([
        AccountRequest(channel_id=CHAN_1, ts=old_ts, requester_id=BUYER_1, text="Нужен бан",
                       created_at=float(old_ts)),
        AccountRequest(channel_id=CHAN_1, ts=recent_ts, requester_id=BUYER_1, text="Нужен прокси",
                       created_at=float(recent_ts)),
    ])
    db.commit()

    client = FakeSlackClient(
        channels=[{"id": CHAN_1, "is_member": True}],
        histories={CHAN_1: []},
    )
    sr.backfill_recent_history(client, db=db, days=20, now=now)
    assert db.get(AccountRequest, (CHAN_1, old_ts)) is None
    assert db.get(AccountRequest, (CHAN_1, recent_ts)) is not None


def test_stats_for_period_and_breakdowns(db):
    # Wednesday 2026-12-16 15:00 MSK = 12:00 UTC
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    today_ts = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc).timestamp()
    week_ts = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc).timestamp()   # Monday
    month_ts = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc).timestamp()

    db.add_all([
        # Today, resolved in 10m (600s), first response in 2m (120s) by WORKER_1
        AccountRequest(channel_id=CHAN_1, ts="1", requester_id=BUYER_1, handler_id=WORKER_1,
                       text="a", created_at=today_ts, first_response_at=today_ts + 120,
                       resolved_at=today_ts + 600, resolved_by="phrase"),
        # Monday, resolved in 30m (1800s), first response in 4m (240s) by WORKER_1
        AccountRequest(channel_id=CHAN_1, ts="2", requester_id=BUYER_1, handler_id=WORKER_1,
                       text="b", created_at=week_ts, first_response_at=week_ts + 240,
                       resolved_at=week_ts + 1800, resolved_by="llm"),
        # Earlier this month, resolved in 60m (3600s) by WORKER_2
        AccountRequest(channel_id=CHAN_2, ts="3", requester_id=BUYER_2, handler_id=WORKER_2,
                       text="c", created_at=month_ts, first_response_at=month_ts + 300,
                       resolved_at=month_ts + 3600, resolved_by="llm"),
        # Still open today in CHAN_2
        AccountRequest(channel_id=CHAN_2, ts="4", requester_id=BUYER_2, handler_id=None,
                       text="d", created_at=today_ts + 60, resolved_at=None),
    ])
    db.commit()

    day = sr.stats_for_period(db, "day", now=now)
    assert day["created_count"] == 2
    assert day["resolved_count"] == 1
    assert day["open_count"] == 1
    assert day["avg_resolution_seconds"] == pytest.approx(600.0)
    assert day["avg_first_response_seconds"] == pytest.approx(120.0)

    week = sr.stats_for_period(db, "week", now=now)
    assert week["created_count"] == 3
    assert week["resolved_count"] == 2
    assert week["avg_resolution_seconds"] == pytest.approx(1200.0)
    assert week["median_resolution_seconds"] == pytest.approx(1200.0)

    month = sr.stats_for_period(db, "month", now=now)
    assert month["created_count"] == 4
    assert month["resolved_count"] == 3
    assert month["open_count"] == 1
    assert month["avg_resolution_seconds"] == pytest.approx(2000.0)
    assert month["median_resolution_seconds"] == pytest.approx(1800.0)
    assert month["by_handler"] == [
        {"handler_id": WORKER_1, "resolved_count": 2,
         "avg_resolution_seconds": pytest.approx(1200.0),
         "median_resolution_seconds": pytest.approx(1200.0)},
        {"handler_id": WORKER_2, "resolved_count": 1,
         "avg_resolution_seconds": pytest.approx(3600.0),
         "median_resolution_seconds": pytest.approx(3600.0)},
    ]
    assert month["by_channel"] == [
        {"channel_id": CHAN_1, "created_count": 2, "resolved_count": 2, "open_count": 0},
        {"channel_id": CHAN_2, "created_count": 2, "resolved_count": 1, "open_count": 1},
    ]

    only_c1 = sr.stats_for_period(db, "month", channel_id=CHAN_1, now=now)
    assert only_c1["created_count"] == 2
    assert only_c1["open_count"] == 0
    assert len(sr.list_requests(db, open_only=True)) == 1


# ── History backfill on startup ──────────────────────────────────────────────

def test_backfill_discovers_channels_scans_month_and_skips_reclassifying(db, monkeypatch):
    now = 1_800_000_000.0
    too_old = f"{now - 40 * 86400:.6f}"
    m_done = f"{now - 5 * 86400:.6f}"
    m_chat = f"{now - 4 * 86400:.6f}"
    m_open = f"{now - 3 * 86400:.6f}"

    client = FakeSlackClient(
        channels=[
            {"id": CHAN_1, "is_member": True},
            {"id": CHAN_2, "is_member": False},  # bot not in channel
        ],
        histories={
            CHAN_1: [
                {"user": BUYER_1, "ts": too_old, "text": "Нужен бан старый"},
                {"user": BUYER_1, "ts": m_done, "text": "Нужен прокси", "reply_count": 1},
                {"user": BUYER_1, "ts": m_chat, "text": "Как дела?"},
                {"user": WORKER_1, "ts": f"{now - 3.5 * 86400:.6f}", "text": "бан тест"},
                {"user": BUYER_2, "ts": m_open, "text": "Поставьте пиксель", "reply_count": 1},
            ],
            CHAN_2: [
                {"user": BUYER_1, "ts": m_done, "text": "Нужен бан в чужой группе"},
            ],
        },
        threads={
            (CHAN_1, m_done): [
                {"user": BUYER_1, "ts": m_done, "text": "Нужен прокси"},
                {"user": WORKER_1, "ts": f"{float(m_done) + 120:.6f}", "text": "готово"},
            ],
            (CHAN_1, m_open): [
                {"user": BUYER_2, "ts": m_open, "text": "Поставьте пиксель"},
                {"user": WORKER_2, "ts": f"{float(m_open) + 60:.6f}", "text": "смотрю"},
            ],
        },
    )

    llm_calls: list[str] = []

    def fake_ask(prompt, **kw):
        llm_calls.append(prompt)
        if "Message to classify: Как дела?" in prompt:
            return "no"
        if "Message to classify: Поставьте пиксель" in prompt and "смотрю" not in prompt:
            return "yes"
        return "no"

    def fake_call_json(messages, schema, **kw):
        llm_calls.append(messages[0]["content"])
        return schema(resolved=False, reason="Сотрудник только смотрит заявку")

    monkeypatch.setattr(sr, "ask", fake_ask)
    monkeypatch.setattr(sr, "call_json", fake_call_json)

    summary = sr.backfill_recent_history(client, db=db, days=30, now=now)
    assert summary["channels"] == 1
    assert summary["saved"] == 2
    assert summary["resolved"] == 1
    assert (CHAN_1, m_open) in summary["checked_keys"]
    assert db.get(AccountRequest, (CHAN_1, too_old)) is None
    assert db.get(AccountRequest, (CHAN_2, m_done)) is None

    done_row = db.get(AccountRequest, (CHAN_1, m_done))
    assert done_row.resolved_by == "phrase"
    assert done_row.handler_id == WORKER_1

    open_row = db.get(AccountRequest, (CHAN_1, m_open))
    assert open_row.resolved_at is None
    assert open_row.first_response_at == pytest.approx(float(m_open) + 60)
    assert open_row.open_reason == "Сотрудник только смотрит заявку"

    sync = db.get(SlackChannelSync, CHAN_1)
    assert sync is not None
    assert sync.last_scanned_ts == pytest.approx(float(m_open))

    # Second launch must not re-call LLM on previously scanned messages
    calls_before = len(llm_calls)
    summary2 = sr.backfill_recent_history(client, db=db, days=30, now=now)
    assert summary2["saved"] == 0
    assert len(llm_calls) == calls_before
    # Also confirm catch_up skips keys already checked during backfill in the same startup pass
    reply_calls_before = len(client.calls)
    sr.catch_up_open_requests(client, db=db, skip_keys=summary["checked_keys"])
    assert len(client.calls) == reply_calls_before


def test_backfill_uses_configured_channel_ids_and_preserves_watermark_on_errors(db, monkeypatch):
    monkeypatch.setattr(settings, "SLACK_CHANNEL_IDS", [CHAN_1, CHAN_2])
    now = 1_800_000_000.0
    t1 = f"{now - 100:.6f}"
    t2 = f"{now - 50:.6f}"
    t3 = f"{now - 10:.6f}"

    client = FakeSlackClient(
        histories={
            CHAN_1: [
                {"user": BUYER_1, "ts": t1, "text": "Нужен бан"},
                {"user": BUYER_1, "ts": t2, "text": "Нужен новый пиксель"},
                {"user": BUYER_1, "ts": t3, "text": "Нужен прокси"},
            ],
            CHAN_2: [{"user": BUYER_1, "ts": t1, "text": "Нужен бан"}],
        },
        fail_history_channels={CHAN_2},
    )

    def flaky_ask(prompt, **kw):
        raise LLMError("temporary outage")

    monkeypatch.setattr(sr, "ask", flaky_ask)

    summary = sr.backfill_recent_history(client, db=db, days=30, now=now)
    assert client.list_calls == 0  # skipped conversations_list because SLACK_CHANNEL_IDS is set
    assert summary["saved"] == 2   # t1 and t3 matched phrases

    # Watermark stopped at t1 (before t2's LLM error) so next launch retries t2
    sync1 = db.get(SlackChannelSync, CHAN_1)
    assert sync1 is not None
    assert sync1.last_scanned_ts == pytest.approx(float(t1))
    # Channel 2 failed conversations_history so no watermark was saved
    assert db.get(SlackChannelSync, CHAN_2) is None


# ── Green checkmark reaction resolution ──────────────────────────────────────

def test_reaction_added_from_worker_resolves_request(db, monkeypatch):
    _no_llm(monkeypatch)
    ts = "1700002000.000000"
    sr.handle_message(_msg_event(CHAN_1, ts, BUYER_1, "Нужен прокси"), db=db)

    # Non-worker checkmark and worker non-checkmark reactions are ignored
    assert sr.handle_reaction_added({
        "type": "reaction_added", "user": BUYER_2, "reaction": "white_check_mark",
        "item": {"type": "message", "channel": CHAN_1, "ts": ts}, "event_ts": "1700002050.0",
    }, db=db) == "ignored"
    assert sr.handle_reaction_added({
        "type": "reaction_added", "user": WORKER_1, "reaction": "eyes",
        "item": {"type": "message", "channel": CHAN_1, "ts": ts}, "event_ts": "1700002060.0",
    }, db=db) == "ignored"
    assert db.get(AccountRequest, (CHAN_1, ts)).resolved_at is None

    # Worker checkmark (even with skin-tone suffix) resolves immediately
    assert sr.handle_reaction_added({
        "type": "reaction_added", "user": WORKER_2, "reaction": "white_check_mark::skin-tone-2",
        "item": {"type": "message", "channel": CHAN_1, "ts": ts}, "event_ts": "1700002120.0",
    }, db=db) == "resolved"

    row = db.get(AccountRequest, (CHAN_1, ts))
    assert row.resolved_by == "reaction"
    assert row.handler_id == WORKER_2
    assert row.resolved_at == pytest.approx(1700002120.0)
    assert row.first_response_at == pytest.approx(1700002120.0)


def test_catch_up_and_backfill_resolve_reaction_only_requests(db, monkeypatch):
    _no_llm(monkeypatch)
    now = 1_800_000_000.0
    open_ts = f"{now - 1000:.6f}"
    new_ts = f"{now - 200:.6f}"

    # Pre-existing open request with NO thread replies, only a worker ✅ reaction on parent
    db.add(AccountRequest(channel_id=CHAN_1, ts=open_ts, requester_id=BUYER_1, text="Нужен бан",
                          created_at=float(open_ts)))
    db.commit()

    client = FakeSlackClient(
        channels=[{"id": CHAN_1, "is_member": True}],
        histories={
            CHAN_1: [
                {"user": BUYER_1, "ts": new_ts, "text": "Нужен прокси", "reply_count": 0,
                 "reactions": [{"name": "heavy_check_mark", "users": [WORKER_1]}]},
            ]
        },
        threads={
            (CHAN_1, open_ts): [
                {"user": BUYER_1, "ts": open_ts, "text": "Нужен бан",
                 "reactions": [{"name": "white_check_mark", "users": [WORKER_2]}]},
            ]
        },
    )

    summary = sr.backfill_recent_history(client, db=db, days=30, now=now)
    assert summary["saved"] == 1
    assert summary["resolved"] == 1
    new_row = db.get(AccountRequest, (CHAN_1, new_ts))
    assert new_row.resolved_by == "reaction"
    assert new_row.handler_id == WORKER_1

    assert sr.catch_up_open_requests(client, db=db, skip_keys=summary["checked_keys"]) == 1
    old_row = db.get(AccountRequest, (CHAN_1, open_ts))
    assert old_row.resolved_by == "reaction"
    assert old_row.handler_id == WORKER_2
    assert old_row.resolved_at == pytest.approx(float(open_ts))


def test_slack_call_retries_on_429(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(sr.time, "sleep", lambda s: slept.append(s))

    class RateResp:
        status_code = 429
        headers = {"Retry-After": "3"}

        def get(self, k, d=None):
            return "ratelimited" if k == "error" else d

    class RateErr(Exception):
        response = RateResp()

    attempts = {"n": 0}

    def flaky(channel=None):
        attempts["n"] += 1
        if attempts["n"] < 2:
            raise RateErr("ratelimited")
        return {"ok": True, "channel": channel}

    assert sr._slack_call(flaky, channel=CHAN_1) == {"ok": True, "channel": CHAN_1}
    assert attempts["n"] == 2
    assert slept == [3.0]


def test_startup_catch_up_respects_recheck_flag(monkeypatch):
    calls = {"catch_up": 0, "backfill": 0}

    class DummySession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(sr, "SessionLocal", DummySession)
    monkeypatch.setattr(sr, "prune_old_requests", lambda *a, **kw: 0)
    monkeypatch.setattr(sr, "catch_up_open_requests", lambda *a, **kw: calls.__setitem__("catch_up", calls["catch_up"] + 1) or 0)
    monkeypatch.setattr(
        sr,
        "backfill_recent_history",
        lambda *a, **kw: calls.__setitem__("backfill", calls["backfill"] + 1) or {"channels": 0, "saved": 0, "resolved": 0},
    )

    monkeypatch.setattr(settings, "SLACK_RECHECK_OPEN_ON_STARTUP", False)
    sr._run_startup_tasks(object())
    assert calls == {"catch_up": 0, "backfill": 1}

    monkeypatch.setattr(settings, "SLACK_RECHECK_OPEN_ON_STARTUP", True)
    sr._run_startup_tasks(object())
    assert calls == {"catch_up": 1, "backfill": 2}


def test_slack_message_url_points_at_exact_message():
    assert sr.slack_message_url("C1", "1700000001.000100") == (
        "slack://channel?team=T09T15BDACQ&id=C1&message=1700000001.000100"
    )


# ── Preceding-message context for request classification ─────────────────────

def test_live_classification_prompt_includes_four_preceding_messages(db, monkeypatch):
    prompts: list[str] = []

    def fake_ask(prompt, **kw):
        prompts.append(prompt)
        return "no"

    monkeypatch.setattr(sr, "ask", fake_ask)

    client = FakeSlackClient(histories={
        CHAN_1: [
            {"user": BUYER_1, "ts": "1700002999.000000", "text": "старое сообщение вне окна"},
            {"user": BUYER_1, "ts": "1700003000.000000", "text": "Нужен новый пиксель"},
            {"user": BUYER_2, "ts": "1700003001.000000", "text": "FB долго грузится"},
            {"user": WORKER_1, "ts": "1700003002.000000", "text": "смотрю"},
            {"user": BUYER_1, "ts": "1700003002.500000", "text": "ок жду"},
            {"user": BUYER_2, "ts": "1700003003.000000", "text": "попробуй другой браузер"},
        ]
    })
    assert sr.handle_message(
        _msg_event(CHAN_1, "1700003003.000000", BUYER_2, "попробуй другой браузер"),
        client=client, db=db,
    ) == "not_request"
    assert len(prompts) == 1
    assert "старое сообщение вне окна" not in prompts[0]
    assert "1. Нужен новый пиксель" in prompts[0]
    assert "2. FB долго грузится" in prompts[0]
    assert "3. смотрю" in prompts[0]
    assert "4. ок жду" in prompts[0]
    assert "Message to classify: попробуй другой браузер" in prompts[0]
    assert db.get(AccountRequest, (CHAN_1, "1700003003.000000")) is None


def test_helper_follow_up_is_not_saved_when_context_is_present(db, monkeypatch):
    def fake_ask(prompt, **kw):
        if "Message to classify: у меня тоже самое, поставь другой dns" in prompt:
            if "1. Нужен новый пиксель" in prompt:
                return "no"
            return "yes"
        if "Message to classify: Нужен новый пиксель" in prompt:
            return "yes"
        return "no"

    monkeypatch.setattr(sr, "ask", fake_ask)

    client = FakeSlackClient(histories={
        CHAN_1: [
            {"user": BUYER_1, "ts": "1700003101.000000", "text": "Нужен новый пиксель"},
            {"user": BUYER_2, "ts": "1700003102.000000", "text": "у меня тоже самое, поставь другой dns"},
        ]
    })
    assert sr.handle_message(
        _msg_event(CHAN_1, "1700003101.000000", BUYER_1, "Нужен новый пиксель"),
        client=client, db=db,
    ) == "saved"
    assert sr.handle_message(
        _msg_event(CHAN_1, "1700003102.000000", BUYER_2, "у меня тоже самое, поставь другой dns"),
        client=client, db=db,
    ) == "not_request"
    assert db.get(AccountRequest, (CHAN_1, "1700003101.000000")) is not None
    assert db.get(AccountRequest, (CHAN_1, "1700003102.000000")) is None


def test_backfill_classification_uses_preceding_messages(db, monkeypatch):
    now = 1_800_000_000.0
    t1 = f"{now - 300:.6f}"
    t2 = f"{now - 200:.6f}"
    t3 = f"{now - 100:.6f}"
    prompts: list[str] = []

    def fake_ask(prompt, **kw):
        prompts.append(prompt)
        if "Message to classify: может просто перелогиниться" in prompt:
            return "no"
        return "yes"

    monkeypatch.setattr(sr, "ask", fake_ask)
    client = FakeSlackClient(
        channels=[{"id": CHAN_1, "is_member": True}],
        histories={
            CHAN_1: [
                {"user": BUYER_1, "ts": t1, "text": "Нужен новый пиксель"},
                {"user": BUYER_2, "ts": t2, "text": "может просто перелогиниться"},
                {"user": BUYER_1, "ts": t3, "text": "Поставьте новый кабинет"},
            ]
        },
    )

    summary = sr.backfill_recent_history(client, db=db, days=30, now=now)
    assert summary["saved"] == 2
    helper_prompt = next(p for p in prompts if "может просто перелогиниться" in p)
    assert "Нужен новый пиксель" in helper_prompt
    later_prompt = next(p for p in prompts if "Message to classify: Поставьте новый кабинет" in p)
    assert "Нужен новый пиксель" in later_prompt
    assert "может просто перелогиниться" in later_prompt
    assert db.get(AccountRequest, (CHAN_1, t2)) is None
    assert db.get(AccountRequest, (CHAN_1, t1)) is not None
    assert db.get(AccountRequest, (CHAN_1, t3)) is not None


# ── Check mark is the first resolution signal ────────────────────────────────

def test_thread_reply_resolves_from_parent_checkmark_without_llm(db, monkeypatch):
    _no_llm(monkeypatch)
    parent_ts = "1700003200.000000"
    sr.handle_message(_msg_event(CHAN_1, parent_ts, BUYER_1, "Нужен прокси"), db=db)

    client = FakeSlackClient({
        (CHAN_1, parent_ts): [
            {"user": BUYER_1, "ts": parent_ts, "text": "Нужен прокси",
             "reactions": [{"name": "white_check_mark", "users": [WORKER_1]}]},
            {"user": WORKER_1, "ts": "1700003210.000000", "text": "смотрю сейчас"},
        ]
    })
    assert sr.handle_message(
        _msg_event(CHAN_1, "1700003210.000000", WORKER_1, "смотрю сейчас", thread_ts=parent_ts),
        client=client, db=db,
    ) == "resolved"

    row = db.get(AccountRequest, (CHAN_1, parent_ts))
    assert row.resolved_by == "reaction"
    assert row.handler_id == WORKER_1
    assert row.resolved_at == pytest.approx(1700003210.0)
    # Only the parent lookup; full thread / LLM are skipped.
    assert client.calls == [{"channel": CHAN_1, "ts": parent_ts, "limit": 1, "inclusive": True, "cursor": None}]

    follow_up = _msg_event(CHAN_1, "1700003220.000000", WORKER_2, "ещё комментарий", thread_ts=parent_ts)
    assert sr.handle_message(follow_up, client=client, db=db) == "ignored"
    assert len(client.calls) == 1


def test_catch_up_and_backfill_prefer_checkmark_over_thread_replies(db, monkeypatch):
    _no_llm(monkeypatch)
    now = 1_800_000_000.0
    open_ts = f"{now - 1000:.6f}"
    new_ts = f"{now - 200:.6f}"

    db.add(AccountRequest(channel_id=CHAN_1, ts=open_ts, requester_id=BUYER_1, text="Нужен бан",
                          created_at=float(open_ts)))
    db.commit()

    client = FakeSlackClient(
        channels=[{"id": CHAN_1, "is_member": True}],
        histories={
            CHAN_1: [
                {"user": BUYER_1, "ts": new_ts, "text": "Нужен прокси", "reply_count": 1,
                 "reactions": [{"name": "white_check_mark", "users": [WORKER_1]}]},
            ]
        },
        threads={
            (CHAN_1, open_ts): [
                {"user": BUYER_1, "ts": open_ts, "text": "Нужен бан",
                 "reactions": [{"name": "white_check_mark", "users": [WORKER_2]}]},
                {"user": WORKER_1, "ts": f"{float(open_ts) + 30:.6f}", "text": "смотрю"},
            ],
            (CHAN_1, new_ts): [
                {"user": BUYER_1, "ts": new_ts, "text": "Нужен прокси",
                 "reactions": [{"name": "white_check_mark", "users": [WORKER_1]}]},
                {"user": WORKER_2, "ts": f"{float(new_ts) + 20:.6f}", "text": "смотрю"},
            ],
        },
    )

    summary = sr.backfill_recent_history(client, db=db, days=30, now=now)
    assert summary["saved"] == 1
    assert summary["resolved"] == 1
    new_row = db.get(AccountRequest, (CHAN_1, new_ts))
    assert new_row.resolved_by == "reaction"
    assert new_row.handler_id == WORKER_1
    # Check mark on the history message skips thread fetch during backfill.
    assert client.calls == []

    assert sr.catch_up_open_requests(client, db=db, skip_keys=summary["checked_keys"]) == 1
    old_row = db.get(AccountRequest, (CHAN_1, open_ts))
    assert old_row.resolved_by == "reaction"
    assert old_row.handler_id == WORKER_2
    assert old_row.resolved_at == pytest.approx(float(open_ts))
    # Catch-up only needs the parent message to see the check mark.
    assert client.calls == [{"channel": CHAN_1, "ts": open_ts, "limit": 1, "inclusive": True, "cursor": None}]



