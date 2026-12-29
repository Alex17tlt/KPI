"""Tests for the Telegram department requests bot state machine and wizard flows."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base
from app.models import Department, FarmEgorRequest, FarmEgorTgSession, FarmEgorTgUser
from app.rules import load_template
from app.services import farm_egor_bot as bot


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
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_NAME", "Егор")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_NAME", "Саша")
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


def _seed_profile(db, user_id: str, *, tag: str = "alpha-tag", operator_id: str = "") -> None:
    db.add(FarmEgorTgUser(
        tg_user_id=user_id,
        tag=tag,
        preferred_operator_tg_id=operator_id,
        updated_at=1.0,
    ))
    db.commit()


def test_first_start_requires_tag_for_non_operator(bot_env):
    db, calls, _dept = bot_env
    bot.handle_update(_msg(111, "/start"), db=db)
    wiz = db.get(FarmEgorTgSession, "111")
    assert wiz is not None and wiz.flow == "onboard" and wiz.step == "tag"
    assert any("тэг" in (p.get("text") or "").lower() for m, p in calls if m == "sendMessage")

    bot.handle_update(_msg(111, "buyer-tag"), db=db)
    profile = db.get(FarmEgorTgUser, "111")
    assert profile is not None and profile.tag == "buyer-tag"
    assert db.get(FarmEgorTgSession, "111") is None


def test_operator_start_skips_tag_onboarding(bot_env):
    db, calls, _dept = bot_env
    bot.handle_update(_msg(999, "/start", username="operator"), db=db)
    assert db.get(FarmEgorTgSession, "999") is None
    texts = [p.get("text") or "" for m, p in calls if m == "sendMessage"]
    assert any("Фарм заявки" in t and "Выберите действие" in t for t in texts)


def test_full_wizard_create_take_complete_with_new_soc(bot_env):
    db, calls, dept = bot_env
    _seed_profile(db, "111")

    bot.handle_update(_msg(111, "/start"), db=db)
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    wiz = db.get(FarmEgorTgSession, "111")
    assert wiz is not None and wiz.step == "target_soc"
    bot.handle_update(_cb(111, "dr:wiz:new_soc"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:new_bm"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:cons:log"), db=db)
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

    wiz = db.get(FarmEgorTgSession, "111")
    assert wiz is not None and wiz.step == "confirm"
    confirm_msg = [p for m, p in calls if m == "sendMessage" and "Проверьте заявку" in (p.get("text") or "")][-1]
    buttons = [b["callback_data"] for row in confirm_msg["reply_markup"]["inline_keyboard"] for b in row]
    assert "dr:wiz:edit:ad_accounts_count" in buttons
    assert "dr:wiz:edit:target_soc" in buttons
    assert "dr:wiz:confirm" in buttons

    bot.handle_update(_cb(111, "dr:wiz:edit:ad_accounts_count"), db=db)
    wiz = db.get(FarmEgorTgSession, "111")
    assert wiz is not None and wiz.step == "ad_accounts_count" and wiz.draft_json.get("editing") is True
    bot.handle_update(_msg(111, "7"), db=db)
    wiz = db.get(FarmEgorTgSession, "111")
    assert wiz is not None and wiz.step == "confirm"
    assert wiz.draft_json["ad_accounts_count"] == 7
    assert wiz.draft_json["consumable_type"] == "log"
    assert not wiz.draft_json.get("editing")

    bot.handle_update(_cb(111, "dr:wiz:edit:target_soc"), db=db)
    bot.handle_update(_msg(111, "Edited Soc"), db=db)
    wiz = db.get(FarmEgorTgSession, "111")
    assert wiz is not None and wiz.step == "confirm"
    assert wiz.draft_json["target_soc"] == "Edited Soc"
    assert wiz.draft_json["needs_new_soc"] is False
    assert wiz.draft_json["needs_new_bm"] is True

    bot.handle_update(_cb(111, "dr:wiz:edit:priority"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:edit_back"), db=db)
    wiz = db.get(FarmEgorTgSession, "111")
    assert wiz is not None and wiz.step == "confirm"
    assert wiz.draft_json["priority"] == "urgent"

    bot.handle_update(_cb(111, "dr:wiz:confirm"), db=db)
    req = db.query(FarmEgorRequest).one()
    assert req.ad_accounts_count == 7
    assert req.creation_data_json["target_soc"] == "Edited Soc"
    assert req.needs_new_soc is False
    assert req.priority == "urgent"


def test_second_request_reuses_tag_and_skips_operator_when_only_one(bot_env):
    db, _calls, _dept = bot_env
    _seed_profile(db, "111", tag="keep-me")
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    wiz = db.get(FarmEgorTgSession, "111")
    assert wiz is not None
    assert wiz.step == "target_soc"
    assert wiz.draft_json["tag"] == "keep-me"
    assert wiz.draft_json["assigned_operator_tg_id"] == "999"


def test_requester_cancel_while_new_and_wizard_cancel(bot_env):
    db, _calls, _dept = bot_env
    _seed_profile(db, "111")

    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    bot.handle_update(_msg(111, "/cancel"), db=db)
    assert db.get(FarmEgorTgSession, "111") is None

    req = bot.create_request(
        db,
        queue_key="farm_egor",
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
    monkeypatch.setattr(settings, "FARM_EGOR_OPERATOR_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_TG_ID", "999")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_TG_ID", "888")

    assert bot._operator_ids() == ["999", "888"]
    assert bot._operator_name("999") == "Егор"
    assert bot._operator_name("888") == "Саша"
    assert bot._is_operator("777") is False

    _seed_profile(db, "111", tag="multi-op")
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    wiz = db.get(FarmEgorTgSession, "111")
    assert wiz is not None and wiz.step == "operator"
    bot.handle_update(_cb(111, "dr:wiz:op:888"), db=db)
    profile = db.get(FarmEgorTgUser, "111")
    assert profile is not None and profile.preferred_operator_tg_id == "888"

    # Sasha (888) gets his dedicated flow: Выдача -> Сетап -> кол-во -> confirm
    wiz = db.get(FarmEgorTgSession, "111")
    assert wiz is not None and wiz.step == "sasha_action"
    bot.handle_update(_cb(111, "dr:wiz:s_act:issue"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:s_kind:issue_setup"), db=db)
    bot.handle_update(_msg(111, "3"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:confirm"), db=db)

    req = db.query(FarmEgorRequest).one()
    assert req.request_kind == "issue_setup"
    assert req.creation_data_json["assigned_operator_tg_id"] == "888"
    sent_to = [p["chat_id"] for m, p in calls if m == "sendMessage" and "Заявка #" in p["text"]]
    assert "888" in sent_to
    assert "999" not in sent_to

    bot.handle_update(_cb(999, f"dr:take:{req.id}", username="egor"), db=db)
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
    wiz = db.get(FarmEgorTgSession, "111")
    assert wiz is not None and wiz.step == "sasha_action"
    assert wiz.draft_json["assigned_operator_tg_id"] == "888"


def test_legacy_comma_separated_operator_ids_still_work(bot_env, monkeypatch):
    db, _calls, _dept = bot_env
    monkeypatch.setattr(settings, "FARM_EGOR_OPERATOR_TG_ID", "999, 888 , 999")
    assert bot._operator_ids() == ["999", "888"]
    assert bot._is_operator("999") is True
    assert bot._is_operator("888") is True


def test_take_from_active_list_updates_clicked_card_with_complete_button(bot_env):
    db, calls, _dept = bot_env
    req = bot.create_request(
        db,
        queue_key="farm_egor",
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
    monkeypatch.setattr(settings, "FARM_EGOR_OPERATOR_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_EGOR_UNTAKEN_REMIND_MINUTES", 30)
    monkeypatch.setattr(settings, "FARM_EGOR_IN_PROGRESS_REMIND_MINUTES", 120)
    monkeypatch.setattr(settings, "FARM_EGOR_REMIND_REPEAT_MINUTES", 60)

    req_new = bot.create_request(
        db,
        queue_key="farm_egor",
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
        queue_key="farm_egor",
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

    monkeypatch.setattr(settings, "FARM_EGOR_REMIND_REPEAT_MINUTES", 0)
    assert bot.send_overdue_reminders(db, now=1000.0 + 500 * 60) == {"untaken": 0, "in_progress": 0}
    assert req_new.status == "new"


def test_sasha_unban_placeholder_and_setup_to_account_flow(bot_env, monkeypatch):
    from app.models import FarmAdAccount, FarmSocialAccount
    from app.services.farm_accounts import find_ad_account_by_id

    db, calls, _dept = bot_env
    monkeypatch.setattr(settings, "FARM_EGOR_OPERATOR_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_TG_ID", "999")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_TG_ID", "888")
    monkeypatch.setattr(settings, "NOCODB_API_TOKEN", "")

    _seed_profile(db, "111", tag="team-s", operator_id="888")

    # Unban branch is a placeholder
    bot.handle_update(_cb(111, "dr:menu:create"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:s_act:unban"), db=db)
    assert db.query(FarmEgorRequest).count() == 0
    assert any("разработке" in (p.get("text") or "").lower() for m, p in calls if m == "sendMessage")

    # Setup flow: Выдача -> Сетап -> qty -> confirm -> take -> complete (soc, bm_id, ad_account_ids)
    bot.handle_update(_cb(111, "dr:wiz:s_act:issue"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:s_kind:issue_setup"), db=db)
    bot.handle_update(_msg(111, "2"), db=db)
    bot.handle_update(_cb(111, "dr:wiz:confirm"), db=db)

    setup_req = db.query(FarmEgorRequest).one()
    assert setup_req.request_kind == "issue_setup"
    assert setup_req.ad_accounts_count == 2

    bot.handle_update(_cb(888, f"dr:take:{setup_req.id}", username="sasha"), db=db)
    bot.handle_update(_cb(888, f"dr:done:{setup_req.id}", username="sasha"), db=db)
    bot.handle_update(_msg(888, "King Sasha 1", username="sasha"), db=db)
    bot.handle_update(_msg(888, "BM-777", username="sasha"), db=db)
    bot.handle_update(_msg(888, "act100, act101", username="sasha"), db=db)

    db.refresh(setup_req)
    assert setup_req.status == "done"
    assert setup_req.cost is None
    assert setup_req.completion_data_json["bm_id"] == "BM-777"
    assert db.query(FarmSocialAccount).count() == 1
    soc = db.query(FarmSocialAccount).one()
    assert soc.name == "King Sasha 1"
    assert soc.bm_id == "BM-777"
    assert soc.owner_tg_id == "111"
    assert soc.owner_tag == "team-s"

    assert db.query(FarmAdAccount).count() == 2
    found = find_ad_account_by_id(db, "#ACT100")
    assert found is not None and found.bm_id == "BM-777" and found.social_name == "King Sasha 1"

    # A DIFFERENT Telegram user sharing the same tag ("team-s") sees the social in Кабинет flow!
    _seed_profile(db, "222", tag="team-s", operator_id="888")
    calls.clear()
    bot.handle_update(_cb(222, "dr:menu:create"), db=db)
    bot.handle_update(_cb(222, "dr:wiz:s_act:issue"), db=db)
    bot.handle_update(_cb(222, "dr:wiz:s_kind:issue_account"), db=db)
    soc_msg = [p for m, p in calls if m == "sendMessage" and "Выберите" in (p.get("text") or "")][-1]
    cb_datas = [b["callback_data"] for row in soc_msg["reply_markup"]["inline_keyboard"] for b in row]
    assert f"dr:wiz:s_soc:{soc.id}" in cb_datas

    bot.handle_update(_cb(222, f"dr:wiz:s_soc:{soc.id}"), db=db)
    bot.handle_update(_msg(222, "1"), db=db)
    bot.handle_update(_cb(222, "dr:wiz:confirm"), db=db)

    acct_req = db.query(FarmEgorRequest).order_by(FarmEgorRequest.id.desc()).first()
    assert acct_req is not None and acct_req.request_kind == "issue_account"
    assert acct_req.creation_data_json["target_soc"] == "King Sasha 1"
    assert acct_req.creation_data_json["bm_id"] == "BM-777"

    # Completion for Кабинет is 1 step: ad_account_ids only
    bot.handle_update(_cb(888, f"dr:take:{acct_req.id}", username="sasha"), db=db)
    bot.handle_update(_cb(888, f"dr:done:{acct_req.id}", username="sasha"), db=db)
    wiz_op = db.get(FarmEgorTgSession, "888")
    assert wiz_op is not None and wiz_op.step == "ad_account_ids"
    bot.handle_update(_msg(888, "act200", username="sasha"), db=db)

    db.refresh(acct_req)
    assert acct_req.status == "done"
    assert db.get(FarmEgorTgSession, "888") is None
    new_acct = find_ad_account_by_id(db, "act200")
    assert new_acct is not None
    assert new_acct.social_account_id == soc.id
    assert new_acct.bm_id == "BM-777"
    assert new_acct.requester_tg_id == "222"


def test_sasha_account_no_socials_manual_entry_and_switch_operator_on_confirm(bot_env, monkeypatch):
    db, calls, _dept = bot_env
    monkeypatch.setattr(settings, "FARM_EGOR_OPERATOR_TG_ID", "")
    monkeypatch.setattr(settings, "FARM_OPERATOR_EGOR_TG_ID", "999")
    monkeypatch.setattr(settings, "FARM_OPERATOR_SASHA_TG_ID", "888")

    _seed_profile(db, "333", tag="fresh-user", operator_id="888")
    bot.handle_update(_cb(333, "dr:menu:create"), db=db)
    bot.handle_update(_cb(333, "dr:wiz:s_act:issue"), db=db)
    bot.handle_update(_cb(333, "dr:wiz:s_kind:issue_account"), db=db)

    # No socials exist -> prompt offers manual entry & switch to setup
    msg = [p for m, p in calls if m == "sendMessage"][-1]
    assert "не найдено" in msg["text"].lower()
    bot.handle_update(_cb(333, "dr:wiz:s_soc_manual"), db=db)
    bot.handle_update(_msg(333, "Legacy Soc"), db=db)
    bot.handle_update(_msg(333, "1"), db=db)
    wiz = db.get(FarmEgorTgSession, "333")
    assert wiz is not None and wiz.step == "confirm"

    # Switch operator from Sasha (888) to Egor (999) on confirm -> resets into Egor flow keeping tag
    bot.handle_update(_cb(333, "dr:wiz:edit:operator"), db=db)
    bot.handle_update(_cb(333, "dr:wiz:op:999"), db=db)
    wiz = db.get(FarmEgorTgSession, "333")
    assert wiz is not None and wiz.step == "target_soc"
    assert wiz.draft_json["tag"] == "fresh-user"
    assert wiz.draft_json["assigned_operator_tg_id"] == "999"
    assert "request_kind" not in wiz.draft_json
