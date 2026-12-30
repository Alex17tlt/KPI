"""Tests for the Telegram department requests bot state machine and wizard flows."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base
from app.models import Department, FarmRequest, FarmRequestTgSession, FarmRequestTgUser
from app.rules import load_template
from app.services import farm_requests_bot as bot


def _creation(**overrides):
    data = {
        "tag": "beta",
        "target_soc": "Existing Soc",
        "needs_new_soc": False,
        "target_bm": "Existing BM",
        "needs_new_bm": False,
        "consumable_type": "avtik",
        "ad_accounts_count": 2,
        "tz_currency": "UTC+0 EUR",
        "priority": "normal",
    }
    data.update(overrides)
    return data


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
        request_queue_key="farm_requests",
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

    monkeypatch.setattr(settings, "FARM_REQUESTS_TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_NAME", "Егор")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_NAME", "Саша")
    monkeypatch.setattr(settings, "FARM_REQUESTS_OPERATOR_TG_ID", "999")
    monkeypatch.setattr(settings, "FARM_REQUESTS_QUEUE_KEY", "farm_requests")
    monkeypatch.setattr(settings, "FARM_REQUESTS_COST_CURRENCY", "$")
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


def _seed_profile(db, user_id: str, *, tag: str = "alpha-tag", operator_id: str = "") -> None:
    db.add(FarmRequestTgUser(
        tg_user_id=user_id,
        tag=tag,
        preferred_operator_tg_id=operator_id,
        updated_at=1.0,
    ))
    db.commit()


def test_first_start_requires_tag_for_non_operator(bot_env):
    db, calls, _dept = bot_env
    bot.handle_update(_msg(111, "/start"), db=db)
    wiz = db.get(FarmRequestTgSession, "111")
    assert wiz is not None and wiz.flow == "onboard" and wiz.step == "tag"
    assert any("тэг" in (p.get("text") or "").lower() for m, p in calls if m == "sendMessage")

    bot.handle_update(_msg(111, "buyer-tag"), db=db)
    profile = db.get(FarmRequestTgUser, "111")
    assert profile is not None and profile.tag == "buyer-tag"
    assert db.get(FarmRequestTgSession, "111") is None


def test_operator_start_skips_tag_onboarding(bot_env):
    db, calls, _dept = bot_env
    bot.handle_update(_msg(999, "/start", username="operator"), db=db)
    assert db.get(FarmRequestTgSession, "999") is None
    texts = [p.get("text") or "" for m, p in calls if m == "sendMessage"]
    assert any("Фарм заявки" in t and "Выберите действие" in t for t in texts)


def test_full_wizard_create_take_complete_with_new_soc(bot_env):
    db, calls, dept = bot_env
    _seed_profile(db, "111")

    bot.handle_update(_msg(111, "/start"), db=db)
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    wiz = db.get(FarmRequestTgSession, "111")
    assert wiz is not None and wiz.step == "target_soc"
    bot.handle_update(_cb(111, "dr:wiz:new_soc"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:new_bm"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:cons:log"), db=db)
    bot.handle_update(_msg(111, "not-a-number"), db=db)
    wiz = db.get(FarmRequestTgSession, "111")
    assert wiz is not None and wiz.step == "ad_accounts_count"
    bot.handle_update(_msg(111, "4"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:skip_tz"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:prio:urgent"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:confirm"), db=db)

    assert db.get(FarmRequestTgSession, "111") is None
    reqs = db.query(FarmRequest).all()
    assert len(reqs) == 1
    req = reqs[0]
    assert req.status == "new"
    assert req.department_id == dept.id
    assert req.tag == "alpha-tag"
    assert req.needs_new_soc is True
    assert req.creation_data_json["needs_new_bm"] is True
    assert req.consumable_type == "log"
    assert req.ad_accounts_count == 4
    assert req.priority == "urgent"
    assert req.requester_tg_message_id is not None
    assert req.operator_tg_id == "999"
    assert req.operator_tg_chat_id == "999"
    assert req.operator_tg_message_id is not None

    bot.handle_update(_cb(222, f"dr:take:{req.id}", username="intruder"), db=db)
    db.refresh(req)
    assert req.status == "new"

    bot.handle_update(_cb(999, f"dr:take:{req.id}", username="operator"), db=db)
    db.refresh(req)
    assert req.status == "in_progress"
    assert req.operator_tg_id == "999"
    assert req.taken_at is not None

    bot.handle_update(_cb(111, f"dr:done:{req.id}"), db=db)
    bot.handle_update(_cb(111, f"dr:cancel:{req.id}"), db=db)
    db.refresh(req)
    assert req.status == "in_progress"

    bot.handle_update(_cb(999, f"dr:done:{req.id}", username="operator"), db=db)
    bot.handle_update(_msg(999, "New King Soc", username="operator"), db=db)
    # Standard flow also requires iterative (account ID + card number) pairs for all 4 requested accounts.
    for idx, (aid, card) in enumerate([
        ("1001", "4111111111111111"),
        ("1002", "4222222222222222"),
        ("1003", "4333333333333333"),
        ("1004", "4444444444444444"),
    ], start=1):
        wiz = db.get(FarmRequestTgSession, "999")
        assert wiz is not None and wiz.step == "ad_account_id"
        bot.handle_update(_msg(999, aid, username="operator"), db=db)
        wiz = db.get(FarmRequestTgSession, "999")
        assert wiz is not None and wiz.step == "ad_account_card"
        if idx == 1:
            bot.handle_update(_msg(999, "123", username="operator"), db=db)
            assert db.get(FarmRequestTgSession, "999").step == "ad_account_card"
        bot.handle_update(_msg(999, card, username="operator"), db=db)
    wiz = db.get(FarmRequestTgSession, "999")
    assert wiz is not None and wiz.step == "cost"
    bot.handle_update(_msg(999, "invalid", username="operator"), db=db)
    db.refresh(req)
    assert req.status == "in_progress"

    bot.handle_update(_msg(999, "240,50", username="operator"), db=db)
    db.refresh(req)
    assert req.status == "done"
    assert db.get(FarmRequestTgSession, "999") is None
    assert req.cost == pytest.approx(240.5)
    assert req.completion_data_json["soc_name"] == "New King Soc"
    assert req.completion_data_json["ad_account_ids"] == "1001, 1002, 1003, 1004"
    assert req.completion_data_json["ad_account_cards"] == [
        {"account_id": "1001", "card_number": "4111111111111111"},
        {"account_id": "1002", "card_number": "4222222222222222"},
        {"account_id": "1003", "card_number": "4333333333333333"},
        {"account_id": "1004", "card_number": "4444444444444444"},
    ]
    assert "result" not in req.completion_data_json
    assert req.resolved_at is not None
    requester_texts = [p.get("text") or "" for m, p in calls if m == "sendMessage" and p.get("chat_id") == "111"]
    assert any("выполнена!" in text and "New King Soc" in text and "1001" in text and "4111111111111111" in text for text in requester_texts)
    assert not any("Результат по заявке" in text for text in requester_texts)

    edited = [p for m, p in calls if m == "editMessageText"]
    assert len(edited) >= 4


def _reach_confirm(db) -> None:
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:new_soc"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:new_bm"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:cons:log"), db=db)
    bot.handle_update(_msg(111, "4"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:skip_tz"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:prio:urgent"), db=db)


def test_edit_draft_fields_before_confirm(bot_env):
    db, calls, _dept = bot_env
    _seed_profile(db, "111")
    _reach_confirm(db)

    wiz = db.get(FarmRequestTgSession, "111")
    assert wiz is not None and wiz.step == "confirm"
    confirm_msg = [p for m, p in calls if m == "sendMessage" and "Проверьте заявку" in (p.get("text") or "")][-1]
    buttons = [b["callback_data"] for row in confirm_msg["reply_markup"]["inline_keyboard"] for b in row]
    assert "dr:wiz:edit:ad_accounts_count" in buttons
    assert "dr:wiz:edit:target_soc" in buttons
    assert "dr:wiz:confirm" in buttons

    bot.handle_update(_cb(111, "dr:wiz:edit:ad_accounts_count"), db=db)
    wiz = db.get(FarmRequestTgSession, "111")
    assert wiz is not None and wiz.step == "ad_accounts_count" and wiz.draft_json.get("editing") is True
    bot.handle_update(_msg(111, "7"), db=db)
    wiz = db.get(FarmRequestTgSession, "111")
    assert wiz is not None and wiz.step == "confirm"
    assert wiz.draft_json["ad_accounts_count"] == 7
    assert wiz.draft_json["consumable_type"] == "log"
    assert not wiz.draft_json.get("editing")

    bot.handle_update(_cb(111, "dr:wiz:edit:target_soc"), db=db)
    bot.handle_update(_msg(111, "Edited Soc"), db=db)
    wiz = db.get(FarmRequestTgSession, "111")
    assert wiz is not None and wiz.step == "confirm"
    assert wiz.draft_json["target_soc"] == "Edited Soc"
    assert wiz.draft_json["needs_new_soc"] is False
    assert wiz.draft_json["needs_new_bm"] is True

    bot.handle_update(_cb(111, "dr:wiz:edit:priority"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:edit_back"), db=db)
    wiz = db.get(FarmRequestTgSession, "111")
    assert wiz is not None and wiz.step == "confirm"
    assert wiz.draft_json["priority"] == "urgent"

    bot.handle_update(_cb(111, "dr:wiz:confirm"), db=db)
    req = db.query(FarmRequest).one()
    assert req.ad_accounts_count == 7
    assert req.creation_data_json["target_soc"] == "Edited Soc"
    assert req.needs_new_soc is False
    assert req.priority == "urgent"


def test_second_request_reuses_tag_and_skips_operator_when_only_one(bot_env):
    db, _calls, _dept = bot_env
    _seed_profile(db, "111", tag="keep-me")
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    wiz = db.get(FarmRequestTgSession, "111")
    assert wiz is not None
    assert wiz.step == "target_soc"
    assert wiz.draft_json["tag"] == "keep-me"
    assert wiz.draft_json["assigned_operator_tg_id"] == "999"


def test_requester_cancel_while_new_and_wizard_cancel(bot_env):
    db, _calls, _dept = bot_env
    _seed_profile(db, "111")

    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    bot.handle_update(_msg(111, "/cancel"), db=db)
    assert db.get(FarmRequestTgSession, "111") is None

    req = bot.create_request(
        db,
        queue_key="farm_requests",
        requester_tg_id="111",
        requester_tg_chat_id="111",
        requester_name="Buyer",
        creation_data=_creation(),
        now=1000.0,
    )
    bot.handle_update(_cb(111, f"dr:cancel:{req.id}"), db=db)
    bot.handle_update(_msg(111, "Уже не нужно"), db=db)
    db.refresh(req)
    assert req.status == "cancelled"
    assert req.cancel_reason == "Уже не нужно"
    assert req.resolved_at is not None


def test_two_named_operators_choice_and_routing(bot_env, monkeypatch):
    db, calls, _dept = bot_env
    monkeypatch.setattr(settings, "FARM_REQUESTS_OPERATOR_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_TG_ID", "999")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_TG_ID", "888")

    assert bot._operator_ids() == ["999", "888"]
    assert bot._operator_name("999") == "Егор"
    assert bot._operator_name("888") == "Саша"
    assert bot._is_operator("777") is False

    _seed_profile(db, "111", tag="multi-op")
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    wiz = db.get(FarmRequestTgSession, "111")
    assert wiz is not None and wiz.step == "operator"
    bot.handle_update(_cb(111, "dr:wiz:op:888"), db=db)
    profile = db.get(FarmRequestTgUser, "111")
    assert profile is not None and profile.preferred_operator_tg_id == "888"

    # Sasha (888) gets his dedicated flow: Выдача -> Соц -> кол-во -> confirm
    wiz = db.get(FarmRequestTgSession, "111")
    assert wiz is not None and wiz.step == "sasha_action"
    bot.handle_update(_cb(111, "dr:wiz:s_act:issue"), db=db)
    kind_msg = [p for m, p in calls if m == "sendMessage" and "Что нужно выдать" in (p.get("text") or "")][-1]
    kind_cbs = [b["callback_data"] for row in kind_msg["reply_markup"]["inline_keyboard"] for b in row]
    assert "dr:wiz:s_kind:issue_setup" in kind_cbs
    assert "dr:wiz:s_kind:issue_soc" in kind_cbs
    assert "dr:wiz:s_kind:issue_bm" in kind_cbs
    assert "dr:wiz:s_kind:issue_account" in kind_cbs
    assert "dr:wiz:s_kind:issue_fan_page" in kind_cbs
    bot.handle_update(_cb(111, "dr:wiz:s_kind:issue_soc"), db=db)
    bot.handle_update(_msg(111, "3"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:confirm"), db=db)

    req = db.query(FarmRequest).one()
    assert req.request_kind == "issue_soc"
    assert req.creation_data_json["assigned_operator_tg_id"] == "888"
    sent_to = [p["chat_id"] for m, p in calls if m == "sendMessage" and "Заявка #" in p["text"]]
    assert "888" in sent_to
    assert "999" not in sent_to

    bot.handle_update(_cb(999, f"dr:take:{req.id}", username="farmer"), db=db)
    db.refresh(req)
    assert req.status == "new"

    calls.clear()
    bot.handle_update(_cb(888, f"dr:take:{req.id}", username="sasha"), db=db)
    db.refresh(req)
    assert req.status == "in_progress"
    assert req.operator_tg_id == "888"
    edited_chats = {p["chat_id"] for m, p in calls if m == "editMessageText"}
    assert {"888", "111"}.issubset(edited_chats)
    assert "999" not in edited_chats

    # Next request remembers Sasha and opens directly on sasha_action
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    wiz = db.get(FarmRequestTgSession, "111")
    assert wiz is not None and wiz.step == "sasha_action"
    assert wiz.draft_json["assigned_operator_tg_id"] == "888"


def test_legacy_comma_separated_operator_ids_still_work(bot_env, monkeypatch):
    db, _calls, _dept = bot_env
    monkeypatch.setattr(settings, "FARM_REQUESTS_OPERATOR_TG_ID", "999, 888 , 999")
    assert bot._operator_ids() == ["999", "888"]
    assert bot._is_operator("999") is True
    assert bot._is_operator("888") is True


def test_take_from_active_list_updates_clicked_card_with_complete_button(bot_env):
    db, calls, _dept = bot_env
    req = bot.create_request(
        db,
        queue_key="farm_requests",
        requester_tg_id="111",
        requester_tg_chat_id="111",
        requester_name="Buyer",
        creation_data=_creation(tag="active-list", consumable_type="log", priority="urgent", tz_currency=""),
        now=1000.0,
    )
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
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_TG_ID", "999")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_TG_ID", "888")
    monkeypatch.setattr(settings, "FARM_REQUESTS_OPERATOR_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_REQUESTS_UNTAKEN_REMIND_MINUTES", 30)
    monkeypatch.setattr(settings, "FARM_REQUESTS_IN_PROGRESS_REMIND_MINUTES", 120)
    monkeypatch.setattr(settings, "FARM_REQUESTS_REMIND_REPEAT_MINUTES", 60)

    req_new = bot.create_request(
        db,
        queue_key="farm_requests",
        requester_tg_id="111",
        requester_tg_chat_id="111",
        requester_name="Buyer",
        creation_data=_creation(
            tag="stale-new",
            target_soc="Soc A",
            consumable_type="log",
            ad_accounts_count=1,
            tz_currency="",
            assigned_operator_tg_id="999",
            assigned_operator_name="Егор",
        ),
        now=1000.0,
    )
    req_prog = bot.create_request(
        db,
        queue_key="farm_requests",
        requester_tg_id="111",
        requester_tg_chat_id="111",
        requester_name="Buyer",
        creation_data=_creation(
            tag="stale-prog",
            target_soc="Soc B",
            consumable_type="avtik",
            tz_currency="",
            priority="urgent",
            assigned_operator_tg_id="888",
            assigned_operator_name="Саша",
        ),
        now=1000.0,
    )
    bot.take_request(db, req_prog.id, operator_tg_id="888", operator_name="Саша", now=1000.0)

    assert bot.send_overdue_reminders(db, now=1000.0 + 10 * 60) == {"untaken": 0, "in_progress": 0}
    assert calls == []

    assert bot.send_overdue_reminders(db, now=1000.0 + 35 * 60) == {"untaken": 1, "in_progress": 0}
    sent_untaken = [p["chat_id"] for m, p in calls if m == "sendMessage"]
    assert sent_untaken == ["999"]
    calls.clear()

    assert bot.send_overdue_reminders(db, now=1000.0 + 50 * 60) == {"untaken": 0, "in_progress": 0}

    assert bot.send_overdue_reminders(db, now=1000.0 + 125 * 60) == {"untaken": 1, "in_progress": 1}
    prog_msgs = [p for m, p in calls if m == "sendMessage" and f"#{req_prog.id}" in p["text"]]
    assert [p["chat_id"] for p in prog_msgs] == ["888"]
    assert any(
        b["callback_data"] == f"dr:done:{req_prog.id}"
        for row in prog_msgs[0]["reply_markup"]["inline_keyboard"]
        for b in row
    )

    monkeypatch.setattr(settings, "FARM_REQUESTS_REMIND_REPEAT_MINUTES", 0)
    assert bot.send_overdue_reminders(db, now=1000.0 + 500 * 60) == {"untaken": 0, "in_progress": 0}
    assert req_new.status == "new"


def test_sasha_unban_placeholder_and_setup_to_account_flow(bot_env, monkeypatch):
    from app.models import FarmAdAccount, FarmSocialAccount
    from app.services.farm_accounts import find_ad_account_by_id

    db, calls, _dept = bot_env
    monkeypatch.setattr(settings, "FARM_REQUESTS_OPERATOR_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_TG_ID", "999")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_TG_ID", "888")
    monkeypatch.setattr(settings, "NOCODB_API_TOKEN", "")

    _seed_profile(db, "111", tag="team-s", operator_id="888")

    # Unban branch is a placeholder
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:s_act:unban"), db=db)
    assert db.query(FarmRequest).count() == 0
    assert any("разработке" in (p.get("text") or "").lower() for m, p in calls if m == "sendMessage")

    # New flow: issue a social, then cabinets / BM / fan page against it.
    bot.handle_update(_cb(111, "dr:wiz:s_act:issue"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:s_kind:issue_soc"), db=db)
    bot.handle_update(_msg(111, "1"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:confirm"), db=db)

    soc_req = db.query(FarmRequest).one()
    assert soc_req.request_kind == "issue_soc"
    bot.handle_update(_cb(888, f"dr:take:{soc_req.id}", username="sasha"), db=db)
    bot.handle_update(_cb(888, f"dr:done:{soc_req.id}", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "soc_names"
    bot.handle_update(_msg(888, "King Sasha 1", username="sasha"), db=db)
    # Mandatory cost step before completing issue_soc.
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "cost"
    db.refresh(soc_req)
    assert soc_req.status == "in_progress"
    bot.handle_update(_msg(888, "not-a-cost", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "cost"
    db.refresh(soc_req)
    assert soc_req.status == "in_progress"
    bot.handle_update(_msg(888, "35,5", username="sasha"), db=db)
    db.refresh(soc_req)
    assert soc_req.status == "done"
    assert soc_req.cost == pytest.approx(35.5)
    assert soc_req.completion_data_json["cost"] == pytest.approx(35.5)
    assert db.get(FarmRequestTgSession, "888") is None
    assert "result" not in soc_req.completion_data_json
    soc = db.query(FarmSocialAccount).one()
    assert soc.name == "King Sasha 1"
    assert db.query(FarmAdAccount).count() == 0

    # Setup flow in Выдача: create via wizard -> soc_name -> bm_id -> iterative (ID + card) pairs -> mandatory cost.
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:s_act:issue"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:s_kind:issue_setup"), db=db)
    wiz_req = db.get(FarmRequestTgSession, "111")
    assert wiz_req is not None and wiz_req.step == "ad_accounts_count"
    bot.handle_update(_msg(111, "2"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:confirm"), db=db)
    setup_req = db.query(FarmRequest).order_by(FarmRequest.id.desc()).first()
    assert setup_req is not None and setup_req.request_kind == "issue_setup"

    calls.clear()
    bot.handle_update(_cb(888, f"dr:take:{setup_req.id}", username="sasha"), db=db)
    bot.handle_update(_cb(888, f"dr:done:{setup_req.id}", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "soc_name"
    bot.handle_update(_msg(888, "King Setup", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "bm_id"
    bot.handle_update(_msg(888, "BM-777", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "ad_account_id"
    bot.handle_update(_msg(888, "act100", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "ad_account_card"
    bot.handle_update(_msg(888, "4111 1111 1111 1111", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "ad_account_id"
    bot.handle_update(_msg(888, "act101", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "ad_account_card"
    bot.handle_update(_msg(888, "5222-2222-2222-2222", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "cost"
    db.refresh(setup_req)
    assert setup_req.status == "in_progress"
    bot.handle_update(_msg(888, "120", username="sasha"), db=db)
    db.refresh(setup_req)
    assert setup_req.status == "done"
    assert setup_req.cost == pytest.approx(120.0)
    assert setup_req.completion_data_json["cost"] == pytest.approx(120.0)
    assert db.get(FarmRequestTgSession, "888") is None
    assert setup_req.completion_data_json["bm_id"] == "BM-777"
    assert setup_req.completion_data_json["ad_account_cards"] == [
        {"account_id": "act100", "card_number": "4111111111111111"},
        {"account_id": "act101", "card_number": "5222222222222222"},
    ]
    setup_soc = db.query(FarmSocialAccount).filter(FarmSocialAccount.name == "King Setup").one()
    assert setup_soc.bm_id == "BM-777"
    found = find_ad_account_by_id(db, "#ACT100")
    assert found is not None and found.bm_id == "BM-777" and found.social_name == "King Setup"
    assert found.card_number == "4111111111111111"
    found2 = find_ad_account_by_id(db, "act101")
    assert found2 is not None and found2.card_number == "5222222222222222"
    setup_buyer_msgs = [p.get("text") or "" for m, p in calls if m == "sendMessage" and p.get("chat_id") == "111"]
    assert any("King Setup" in t and "BM-777" in t and "4111111111111111" in t and "5222222222222222" in t and "$120" in t for t in setup_buyer_msgs)

    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:s_act:issue"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:s_kind:issue_bm"), db=db)
    bot.handle_update(_cb(111, f"dr:wiz:s_soc:{soc.id}"), db=db)
    bot.handle_update(_msg(111, "1"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:confirm"), db=db)
    bm_req = db.query(FarmRequest).order_by(FarmRequest.id.desc()).first()
    assert bm_req is not None and bm_req.request_kind == "issue_bm"
    bot.handle_update(_cb(888, f"dr:take:{bm_req.id}", username="sasha"), db=db)
    bot.handle_update(_cb(888, f"dr:done:{bm_req.id}", username="sasha"), db=db)
    bot.handle_update(_msg(888, "BM-555", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "cost"
    bot.handle_update(_msg(888, "25", username="sasha"), db=db)
    db.refresh(bm_req)
    db.refresh(soc)
    assert bm_req.status == "done"
    assert bm_req.cost == pytest.approx(25.0)
    assert soc.bm_id == "BM-555"

    # A DIFFERENT Telegram user sharing the same tag ("team-s") sees the social in Кабинеты flow.
    _seed_profile(db, "222", tag="team-s", operator_id="888")
    calls.clear()
    bot.handle_update(_cb(222, "dr:menu:create"), db=db)
    bot.handle_update(_cb(222, "dr:wiz:s_act:issue"), db=db)
    bot.handle_update(_cb(222, "dr:wiz:s_kind:issue_account"), db=db)
    soc_msg = [p for m, p in calls if m == "sendMessage" and "Выберите" in (p.get("text") or "")][-1]
    cb_datas = [b["callback_data"] for row in soc_msg["reply_markup"]["inline_keyboard"] for b in row]
    assert f"dr:wiz:s_soc:{soc.id}" in cb_datas

    # Request 2 ad accounts -> farmer must enter ID #1, card #1, ID #2, card #2, then mandatory cost.
    bot.handle_update(_cb(222, f"dr:wiz:s_soc:{soc.id}"), db=db)
    bot.handle_update(_msg(222, "2"), db=db)
    bot.handle_update(_cb(222, "dr:wiz:confirm"), db=db)

    acct_req = db.query(FarmRequest).order_by(FarmRequest.id.desc()).first()
    assert acct_req is not None and acct_req.request_kind == "issue_account"
    assert acct_req.ad_accounts_count == 2
    assert acct_req.creation_data_json["target_soc"] == "King Sasha 1"
    assert acct_req.creation_data_json["bm_id"] == "BM-555"

    calls.clear()
    bot.handle_update(_cb(888, f"dr:take:{acct_req.id}", username="sasha"), db=db)
    bot.handle_update(_cb(888, f"dr:done:{acct_req.id}", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "ad_account_id"

    # Reject multi-ID paste.
    bot.handle_update(_msg(888, "act200, act201", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "ad_account_id"

    # Account 1/2 ID & card (reject short card first).
    bot.handle_update(_msg(888, "#act200", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "ad_account_card"
    bot.handle_update(_msg(888, "1234", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "ad_account_card"
    bot.handle_update(_msg(888, "4242 4242 4242 4242", username="sasha"), db=db)

    # Account 2/2 ID & card (reject duplicate ID first).
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "ad_account_id"
    bot.handle_update(_msg(888, "ACT200", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "ad_account_id"
    bot.handle_update(_msg(888, "act201", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "ad_account_card"
    bot.handle_update(_msg(888, "5555-6666-7777-8888", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "cost"
    bot.handle_update(_msg(888, "40", username="sasha"), db=db)

    db.refresh(acct_req)
    assert acct_req.status == "done"
    assert acct_req.cost == pytest.approx(40.0)
    assert db.get(FarmRequestTgSession, "888") is None
    assert "result" not in acct_req.completion_data_json
    assert acct_req.completion_data_json["ad_account_cards"] == [
        {"account_id": "act200", "card_number": "4242424242424242"},
        {"account_id": "act201", "card_number": "5555666677778888"},
    ]
    new_acct = find_ad_account_by_id(db, "act200")
    assert new_acct is not None
    assert new_acct.social_account_id == soc.id
    assert new_acct.bm_id == "BM-555"
    assert new_acct.requester_tg_id == "222"
    assert new_acct.card_number == "4242424242424242"
    new_acct2 = find_ad_account_by_id(db, "act201")
    assert new_acct2 is not None and new_acct2.card_number == "5555666677778888"
    buyer_msgs = [p.get("text") or "" for m, p in calls if m == "sendMessage" and p.get("chat_id") == "222"]
    assert any("act200" in t and "4242424242424242" in t and "act201" in t and "5555666677778888" in t and "$40" in t for t in buyer_msgs)
    assert not any("Результат по заявке" in t for t in buyer_msgs)

    bot.handle_update(_cb(222, "dr:menu:create"), db=db)
    bot.handle_update(_cb(222, "dr:wiz:s_act:issue"), db=db)
    bot.handle_update(_cb(222, "dr:wiz:s_kind:issue_fan_page"), db=db)
    bot.handle_update(_cb(222, f"dr:wiz:s_soc:{soc.id}"), db=db)
    bot.handle_update(_msg(222, "1"), db=db)
    bot.handle_update(_cb(222, "dr:wiz:confirm"), db=db)
    fp_req = db.query(FarmRequest).order_by(FarmRequest.id.desc()).first()
    assert fp_req is not None and fp_req.request_kind == "issue_fan_page"
    bot.handle_update(_cb(888, f"dr:take:{fp_req.id}", username="sasha"), db=db)
    bot.handle_update(_cb(888, f"dr:done:{fp_req.id}", username="sasha"), db=db)
    bot.handle_update(_msg(888, "FP-Main", username="sasha"), db=db)
    wiz_op = db.get(FarmRequestTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "cost"
    bot.handle_update(_msg(888, "0", username="sasha"), db=db)
    db.refresh(fp_req)
    assert fp_req.status == "done"
    assert fp_req.cost == 0.0
    assert fp_req.completion_data_json["fan_page_ids"] == ["FP-Main"]
    assert db.query(FarmAdAccount).count() == 4


def test_sasha_account_no_socials_manual_entry_and_switch_operator_on_confirm(bot_env, monkeypatch):
    db, calls, _dept = bot_env
    monkeypatch.setattr(settings, "FARM_REQUESTS_OPERATOR_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_TG_ID", "999")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_TG_ID", "888")

    _seed_profile(db, "333", tag="fresh-user", operator_id="888")
    bot.handle_update(_cb(333, "dr:menu:create"), db=db)
    bot.handle_update(_cb(333, "dr:wiz:s_act:issue"), db=db)
    bot.handle_update(_cb(333, "dr:wiz:s_kind:issue_account"), db=db)

    # No socials exist -> prompt offers manual entry & switch to new social
    msg = [p for m, p in calls if m == "sendMessage"][-1]
    assert "не найдено" in msg["text"].lower()
    switch_cbs = [b["callback_data"] for row in msg["reply_markup"]["inline_keyboard"] for b in row]
    assert "dr:wiz:s_kind:issue_soc" in switch_cbs
    bot.handle_update(_cb(333, "dr:wiz:s_soc_manual"), db=db)
    bot.handle_update(_msg(333, "Legacy Soc"), db=db)
    bot.handle_update(_msg(333, "1"), db=db)
    wiz = db.get(FarmRequestTgSession, "333")
    assert wiz is not None and wiz.step == "confirm"

    # Switch operator from Sasha (888) to the other farmer (999) on confirm -> resets into the standard flow keeping tag
    bot.handle_update(_cb(333, "dr:wiz:edit:operator"), db=db)
    bot.handle_update(_cb(333, "dr:wiz:op:999"), db=db)
    wiz = db.get(FarmRequestTgSession, "333")
    assert wiz is not None and wiz.step == "target_soc"
    assert wiz.draft_json["tag"] == "fresh-user"
    assert wiz.draft_json["assigned_operator_tg_id"] == "999"
    assert "request_kind" not in wiz.draft_json


def test_my_stats_button_creates_and_reuses_personal_share_link(bot_env, monkeypatch):
    from app.models import RequestShareLink

    db, calls, _dept = bot_env
    monkeypatch.setattr(settings, "BASE_URL", "https://kpi.example.com")

    bot.handle_update(_cb(444, "dr:menu:my_stats"), db=db)
    links = db.query(RequestShareLink).filter_by(requester_tg_id="444").all()
    assert len(links) == 1
    first_token = links[0].token_raw
    assert first_token
    msg1 = [p for m, p in calls if m == "sendMessage"][-1]
    assert f"https://kpi.example.com/s/requests/{first_token}" in msg1["text"]

    # Second tap reuses the same active link instead of duplicating rows
    bot.handle_update(_cb(444, "dr:menu:my_stats"), db=db)
    links2 = db.query(RequestShareLink).filter_by(requester_tg_id="444").all()
    assert len(links2) == 1
    msg2 = [p for m, p in calls if m == "sendMessage"][-1]
    assert f"https://kpi.example.com/s/requests/{first_token}" in msg2["text"]


def test_operator_creates_off_bot_request_for_registered_buyer(bot_env, monkeypatch):
    from app.models import FarmAdAccount, FarmSocialAccount

    db, calls, _dept = bot_env
    monkeypatch.setattr(settings, "FARM_REQUESTS_OPERATOR_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_TG_ID", "999")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_TG_ID", "888")
    monkeypatch.setattr(settings, "NOCODB_API_TOKEN", "")

    # Non-operator cannot trigger the off-bot menu action.
    bot.handle_update(_cb(111, "dr:menu:create_for"), db=db)
    assert db.get(FarmRequestTgSession, "111") is None

    # No registered buyers yet -> farmer gets a clear notice and no session stays stuck.
    calls.clear()
    bot.handle_update(_cb(888, "dr:menu:create_for", username="sasha"), db=db)
    assert db.get(FarmRequestTgSession, "888") is None
    assert any("нет зарегистрированных заказчиков" in (p.get("text") or "").lower() for m, p in calls if m == "sendMessage")

    # Register buyer 111 with tag "team-off" and a prior social owned by 111.
    _seed_profile(db, "111", tag="team-off", operator_id="888")
    soc = FarmSocialAccount(
        name="Buyer Off Soc", bm_id="BM-OFF", owner_tg_id="111", owner_tag="team-off",
        operator_tg_id="888", operator_name="Саша", active=True, created_at=10.0, updated_at=10.0,
    )
    db.add(soc)
    db.commit()

    # Main menu for operator includes the off-bot button; buyer menu does not.
    calls.clear()
    bot.handle_update(_msg(111, "/menu"), db=db)
    buyer_menu = [p for m, p in calls if m == "sendMessage"][-1]
    buyer_cbs = [b["callback_data"] for row in buyer_menu["reply_markup"]["inline_keyboard"] for b in row]
    assert "dr:menu:create_for" not in buyer_cbs

    calls.clear()
    bot.handle_update(_msg(888, "/menu", username="sasha"), db=db)
    op_menu = [p for m, p in calls if m == "sendMessage"][-1]
    op_cbs = [b["callback_data"] for row in op_menu["reply_markup"]["inline_keyboard"] for b in row]
    assert "dr:menu:create_for" in op_cbs

    # Farmer logs an off-bot Кабинеты request for buyer 111; buyer's socials appear.
    calls.clear()
    bot.handle_update(_cb(888, "dr:menu:create_for", username="sasha"), db=db)
    wiz = db.get(FarmRequestTgSession, "888")
    assert wiz is not None and wiz.step == "on_behalf_requester"
    pick_msg = [p for m, p in calls if m == "sendMessage"][-1]
    pick_cbs = [b["callback_data"] for row in pick_msg["reply_markup"]["inline_keyboard"] for b in row]
    assert "dr:wiz:req:111" in pick_cbs
    assert "dr:wiz:req:888" not in pick_cbs
    assert "dr:wiz:req:999" not in pick_cbs

    bot.handle_update(_cb(888, "dr:wiz:req:111", username="sasha"), db=db)
    bot.handle_update(_cb(888, "dr:wiz:s_act:issue", username="sasha"), db=db)
    bot.handle_update(_cb(888, "dr:wiz:s_kind:issue_account", username="sasha"), db=db)
    soc_msg = [p for m, p in calls if m == "sendMessage" and "Выберите" in (p.get("text") or "")][-1]
    soc_cbs = [b["callback_data"] for row in soc_msg["reply_markup"]["inline_keyboard"] for b in row]
    assert f"dr:wiz:s_soc:{soc.id}" in soc_cbs

    bot.handle_update(_cb(888, f"dr:wiz:s_soc:{soc.id}", username="sasha"), db=db)
    bot.handle_update(_msg(888, "1", username="sasha"), db=db)
    confirm_msg = [p for m, p in calls if m == "sendMessage" and "Проверьте заявку" in (p.get("text") or "")][-1]
    assert "Создано фармером" in confirm_msg["text"]
    assert "вне бота" in confirm_msg["text"]
    confirm_cbs = [b["callback_data"] for row in confirm_msg["reply_markup"]["inline_keyboard"] for b in row]
    assert "dr:wiz:edit:on_behalf_requester" in confirm_cbs
    assert "dr:wiz:edit:operator" not in confirm_cbs

    calls.clear()
    bot.handle_update(_cb(888, "dr:wiz:confirm", username="sasha"), db=db)
    req = db.query(FarmRequest).one()
    assert req.status == "in_progress"
    assert req.taken_at is not None
    assert req.requester_tg_id == "111"
    assert req.tag == "team-off"
    assert req.operator_tg_id == "888"
    assert req.creation_data_json["created_by_operator"] is True
    assert req.creation_data_json["created_by_operator_name"] == "Саша"
    assert req.creation_data_json["on_behalf_requester_tg_id"] == "111"

    # Farmer receives an in_progress card with Complete button; buyer receives a marked card.
    op_cards = [p for m, p in calls if m == "sendMessage" and p.get("chat_id") == "888"]
    assert len(op_cards) == 1
    assert "Создано фармером" in op_cards[0]["text"]
    op_card_cbs = [b["callback_data"] for row in op_cards[0]["reply_markup"]["inline_keyboard"] for b in row]
    assert f"dr:done:{req.id}" in op_card_cbs
    buyer_cards = [p for m, p in calls if m == "sendMessage" and p.get("chat_id") == "111"]
    assert len(buyer_cards) == 1
    assert "Создано фармером" in buyer_cards[0]["text"]

    # Completing immediately attributes the new ad account + card to buyer 111, after mandatory cost.
    bot.handle_update(_cb(888, f"dr:done:{req.id}", username="sasha"), db=db)
    bot.handle_update(_msg(888, "OFF-900", username="sasha"), db=db)
    bot.handle_update(_msg(888, "5177467468580904", username="sasha"), db=db)
    wiz = db.get(FarmRequestTgSession, "888")
    assert wiz is not None and wiz.step == "cost"
    bot.handle_update(_msg(888, "18", username="sasha"), db=db)
    db.refresh(req)
    assert req.status == "done"
    assert req.cost == pytest.approx(18.0)
    acct = db.query(FarmAdAccount).filter_by(account_id="OFF-900").one()
    assert acct.requester_tg_id == "111"
    assert acct.requester_tag == "team-off"
    assert acct.card_number == "5177467468580904"


def test_complete_request_rejects_missing_cost_for_sasha_and_standard(bot_env, monkeypatch):
    db, _calls, _dept = bot_env
    monkeypatch.setattr(settings, "FARM_REQUESTS_OPERATOR_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_TG_ID", "999")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_TG_ID", "888")

    sasha_req = bot.create_request(
        db,
        queue_key="farm_requests",
        requester_tg_id="111",
        requester_tg_chat_id="111",
        requester_name="Buyer",
        creation_data={
            "request_kind": "issue_soc",
            "tag": "team-c",
            "ad_accounts_count": 1,
            "assigned_operator_tg_id": "888",
            "assigned_operator_name": "Саша",
        },
        now=1000.0,
    )
    bot.take_request(db, sasha_req.id, operator_tg_id="888", operator_name="Саша", now=1010.0)
    with pytest.raises(ValueError, match="Cost"):
        bot.complete_request(
            db, sasha_req.id, operator_tg_id="888", operator_name="Саша",
            completion_data={"soc_names": "King No Cost"}, now=1020.0,
        )
    db.refresh(sasha_req)
    assert sasha_req.status == "in_progress"
    assert sasha_req.cost is None

    std_req = bot.create_request(
        db,
        queue_key="farm_requests",
        requester_tg_id="111",
        requester_tg_chat_id="111",
        requester_name="Buyer",
        creation_data=_creation(assigned_operator_tg_id="999", assigned_operator_name="Егор"),
        now=1000.0,
    )
    bot.take_request(db, std_req.id, operator_tg_id="999", operator_name="Егор", now=1010.0)
    with pytest.raises(ValueError, match="Cost"):
        bot.complete_request(
            db, std_req.id, operator_tg_id="999", operator_name="Егор",
            completion_data={
                "soc_name": "King S",
                "ad_account_cards": [{"account_id": "1", "card_number": "4111111111111111"}],
            },
            now=1020.0,
        )
    db.refresh(std_req)
    assert std_req.status == "in_progress"

