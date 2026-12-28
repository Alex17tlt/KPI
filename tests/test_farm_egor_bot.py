"""Tests for the Telegram department requests bot state machine and wizard flows."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base
from app.models import Department, FarmEgorRequest, FarmEgorTgSession
from app.rules import load_template
from app.services import farm_egor_bot as bot


@pytest.fixture()
def bot_env(monkeypatch):
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    maker = sessionmaker(bind=eng)
    db = maker()

    dept = Department(
        slug="ops",
        name="Операционный отдел",
        rules_json=load_template("fixed_salary").model_dump(mode="json"),
        request_queue_key="farm_egor",
    )
    db.add(dept)
    db.commit()

    calls: list[tuple[str, dict]] = []
    next_msg_id = {"val": 100}

    def fake_post(method: str, payload: dict, timeout: float = 10):
        calls.append((method, payload))
        if method == "sendMessage":
            next_msg_id["val"] += 1
            return {"ok": True, "result": {"message_id": next_msg_id["val"]}}
        return {"ok": True, "result": True}

    monkeypatch.setattr(settings, "FARM_EGOR_TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(settings, "FARM_EGOR_OPERATOR_TG_ID", "999")
    monkeypatch.setattr(settings, "FARM_EGOR_QUEUE_KEY", "farm_egor")
    monkeypatch.setattr(settings, "FARM_EGOR_COST_CURRENCY", "$")
    monkeypatch.setattr(bot, "_post", fake_post)

    yield db, calls, dept

    db.close()
    eng.dispose()


def _msg(user_id: int, text: str, *, username: str = "buyer1") -> dict:
    return {
        "message": {
            "chat": {"id": user_id},
            "from": {"id": user_id, "first_name": "Test", "username": username},
            "text": text,
        }
    }


def _cb(user_id: int, data: str, *, cb_id: str = "cb1", username: str = "buyer1") -> dict:
    return {
        "callback_query": {
            "id": cb_id,
            "from": {"id": user_id, "first_name": "Test", "username": username},
            "data": data,
            "message": {"chat": {"id": user_id}, "message_id": 1},
        }
    }


def test_full_wizard_create_take_complete_with_new_soc(bot_env):
    db, calls, dept = bot_env

    # Start -> Create -> Tag -> Needs new soc -> Logs -> Invalid count -> Valid count -> Skip TZ -> Urgent -> Confirm
    bot.handle_update(_msg(111, "/start"), db=db)
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    bot.handle_update(_msg(111, "alpha-tag"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:new_soc"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:cons:logs"), db=db)
    bot.handle_update(_msg(111, "not-a-number"), db=db)
    wiz = db.get(FarmEgorTgSession, "111")
    assert wiz is not None and wiz.step == "ad_accounts_count"
    bot.handle_update(_msg(111, "4"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:skip_tz"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:prio:urgent"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:confirm"), db=db)

    assert db.get(FarmEgorTgSession, "111") is None
    reqs = db.query(FarmEgorRequest).all()
    assert len(reqs) == 1
    req = reqs[0]
    assert req.status == "new"
    assert req.department_id == dept.id
    assert req.tag == "alpha-tag"
    assert req.needs_new_soc is True
    assert req.consumable_type == "logs"
    assert req.ad_accounts_count == 4
    assert req.priority == "urgent"
    assert req.requester_tg_message_id is not None
    assert req.operator_tg_chat_id == "999"
    assert req.operator_tg_message_id is not None

    # Non-operator cannot take
    bot.handle_update(_cb(222, f"dr:take:{req.id}", username="intruder"), db=db)
    db.refresh(req)
    assert req.status == "new"

    # Operator takes in progress
    bot.handle_update(_cb(999, f"dr:take:{req.id}", username="operator"), db=db)
    db.refresh(req)
    assert req.status == "in_progress"
    assert req.operator_tg_id == "999"
    assert req.taken_at is not None

    # Non-operator cannot complete or cancel in_progress
    bot.handle_update(_cb(111, f"dr:done:{req.id}"), db=db)
    bot.handle_update(_cb(111, f"dr:cancel:{req.id}"), db=db)
    db.refresh(req)
    assert req.status == "in_progress"

    # Operator completes: soc_name -> ad_account_ids -> invalid cost -> valid cost
    bot.handle_update(_cb(999, f"dr:done:{req.id}", username="operator"), db=db)
    bot.handle_update(_msg(999, "New King Soc", username="operator"), db=db)
    bot.handle_update(_msg(999, "1001, 1002, 1003, 1004", username="operator"), db=db)
    bot.handle_update(_msg(999, "invalid", username="operator"), db=db)
    db.refresh(req)
    assert req.status == "in_progress"

    bot.handle_update(_msg(999, "240,50", username="operator"), db=db)
    db.refresh(req)
    assert req.status == "done"
    assert req.cost == pytest.approx(240.5)
    assert req.completion_data_json["soc_name"] == "New King Soc"
    assert req.completion_data_json["ad_account_ids"] == "1001, 1002, 1003, 1004"
    assert req.resolved_at is not None

    edited = [p for m, p in calls if m == "editMessageText"]
    assert len(edited) >= 4  # both cards updated on take & done


def test_requester_cancel_while_new_and_wizard_cancel(bot_env):
    db, _calls, _dept = bot_env

    # Cancel wizard mid-way
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    bot.handle_update(_msg(111, "/cancel"), db=db)
    assert db.get(FarmEgorTgSession, "111") is None

    # Create request with explicit soc & tz
    req = bot.create_request(
        db,
        queue_key="farm_egor",
        requester_tg_id="111",
        requester_tg_chat_id="111",
        requester_name="Buyer",
        creation_data={
            "tag": "beta",
            "target_soc": "Existing Soc",
            "needs_new_soc": False,
            "consumable_type": "autoregs",
            "ad_accounts_count": 2,
            "tz_currency": "UTC+0 EUR",
            "priority": "normal",
        },
        now=1000.0,
    )
    bot.handle_update(_cb(111, f"dr:cancel:{req.id}"), db=db)
    bot.handle_update(_msg(111, "Уже не нужно"), db=db)
    db.refresh(req)
    assert req.status == "cancelled"
    assert req.cancel_reason == "Уже не нужно"
    assert req.resolved_at is not None


def test_multiple_operator_ids_receive_and_sync_cards(bot_env, monkeypatch):
    db, calls, _dept = bot_env
    monkeypatch.setattr(settings, "FARM_EGOR_OPERATOR_TG_ID", "999, 888 , 999")

    assert bot._operator_ids() == ["999", "888"]
    assert bot._is_operator("999") is True
    assert bot._is_operator("888") is True
    assert bot._is_operator("777") is False

    # Create through wizard
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    bot.handle_update(_msg(111, "multi-op"), db=db)
    bot.handle_update(_msg(111, "Soc X"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:cons:logs"), db=db)
    bot.handle_update(_msg(111, "1"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:skip_tz"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:prio:normal"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:confirm"), db=db)

    req = db.query(FarmEgorRequest).one()
    sent_to = [p["chat_id"] for m, p in calls if m == "sendMessage" and "Заявка #" in p["text"]]
    assert "999" in sent_to and "888" in sent_to

    # Second operator takes it in work -> both operator cards and requester card get edited
    calls.clear()
    bot.handle_update(_cb(888, f"dr:take:{req.id}", username="tester_op"), db=db)
    db.refresh(req)
    assert req.status == "in_progress"
    assert req.operator_tg_id == "888"
    edited_chats = {p["chat_id"] for m, p in calls if m == "editMessageText"}
    assert {"999", "888", "111"}.issubset(edited_chats)


def test_take_from_active_list_updates_clicked_card_with_complete_button(bot_env):
    db, calls, _dept = bot_env
    req = bot.create_request(
        db,
        queue_key="farm_egor",
        requester_tg_id="111",
        requester_tg_chat_id="111",
        requester_name="Buyer",
        creation_data={
            "tag": "active-list",
            "target_soc": "Soc Z",
            "needs_new_soc": False,
            "consumable_type": "logs",
            "ad_accounts_count": 2,
            "tz_currency": "",
            "priority": "urgent",
        },
        now=1000.0,
    )
    # Operator clicks a card from «Активные заявки» whose message_id (555) is not stored on req
    cb = {
        "callback_query": {
            "id": "cb-active",
            "from": {"id": 999, "first_name": "Op", "username": "op"},
            "data": f"dr:take:{req.id}",
            "message": {"chat": {"id": 999}, "message_id": 555},
        }
    }
    bot.handle_update(cb, db=db)
    db.refresh(req)
    assert req.status == "in_progress"
    edited = [p for m, p in calls if m == "editMessageText" and p["message_id"] == 555]
    assert len(edited) == 1
    buttons = [b["callback_data"] for row in edited[0]["reply_markup"]["inline_keyboard"] for b in row]
    assert f"dr:done:{req.id}" in buttons
    assert f"dr:cancel:{req.id}" in buttons


def test_overdue_reminders_untaken_and_in_progress(bot_env, monkeypatch):
    db, calls, _dept = bot_env
    monkeypatch.setattr(settings, "FARM_EGOR_OPERATOR_TG_ID", "999,888")
    monkeypatch.setattr(settings, "FARM_EGOR_UNTAKEN_REMIND_MINUTES", 30)
    monkeypatch.setattr(settings, "FARM_EGOR_IN_PROGRESS_REMIND_MINUTES", 120)
    monkeypatch.setattr(settings, "FARM_EGOR_REMIND_REPEAT_MINUTES", 60)

    req_new = bot.create_request(
        db,
        queue_key="farm_egor",
        requester_tg_id="111",
        requester_tg_chat_id="111",
        requester_name="Buyer",
        creation_data={
            "tag": "stale-new",
            "target_soc": "Soc A",
            "needs_new_soc": False,
            "consumable_type": "logs",
            "ad_accounts_count": 1,
            "tz_currency": "",
            "priority": "normal",
        },
        now=1000.0,
    )
    req_prog = bot.create_request(
        db,
        queue_key="farm_egor",
        requester_tg_id="111",
        requester_tg_chat_id="111",
        requester_name="Buyer",
        creation_data={
            "tag": "stale-prog",
            "target_soc": "Soc B",
            "needs_new_soc": False,
            "consumable_type": "autoregs",
            "ad_accounts_count": 2,
            "tz_currency": "",
            "priority": "urgent",
        },
        now=1000.0,
    )
    bot.take_request(db, req_prog.id, operator_tg_id="888", operator_name="Op888", now=1000.0)

    # Too early -> nothing sent
    assert bot.send_overdue_reminders(db, now=1000.0 + 10 * 60) == {"untaken": 0, "in_progress": 0}
    assert calls == []

    # 35 min later -> untaken reminder sent to both operators
    assert bot.send_overdue_reminders(db, now=1000.0 + 35 * 60) == {"untaken": 1, "in_progress": 0}
    sent_untaken = [p["chat_id"] for m, p in calls if m == "sendMessage"]
    assert sent_untaken == ["999", "888"]
    calls.clear()

    # 50 min later -> before repeat window (60 min) -> nothing sent
    assert bot.send_overdue_reminders(db, now=1000.0 + 50 * 60) == {"untaken": 0, "in_progress": 0}

    # 125 min later -> both untaken (repeat after 90 min) and in_progress (first at 125 min) fire
    assert bot.send_overdue_reminders(db, now=1000.0 + 125 * 60) == {"untaken": 1, "in_progress": 1}
    prog_msgs = [p for m, p in calls if m == "sendMessage" and f"#{req_prog.id}" in p["text"]]
    assert [p["chat_id"] for p in prog_msgs] == ["888"]
    assert any(
        b["callback_data"] == f"dr:done:{req_prog.id}"
        for row in prog_msgs[0]["reply_markup"]["inline_keyboard"]
        for b in row
    )

    # Disabled repeat -> no second reminder
    monkeypatch.setattr(settings, "FARM_EGOR_REMIND_REPEAT_MINUTES", 0)
    assert bot.send_overdue_reminders(db, now=1000.0 + 500 * 60) == {"untaken": 0, "in_progress": 0}
    assert req_new.status == "new"
