"""Unit tests for department request field validation and formatting."""
from __future__ import annotations

import pytest

from app.services import farm_requests_fields as f


def test_new_sasha_issue_kinds_validate_and_format():
    c_soc = f.validate_sasha_creation_data({
        "request_kind": "issue_soc",
        "tag": "team-x",
        "ad_accounts_count": 2,
    })
    assert c_soc["needs_new_soc"] is True
    assert c_soc["consumable_type"] == "soc"
    d_soc = f.validate_sasha_completion_data(
        {"soc_names": "King A, King B", "cost": 15, "result": "Соцы King A и King B"},
        request_kind="issue_soc",
    )
    assert d_soc["soc_names"] == ["King A", "King B"]
    assert d_soc["cost"] == 15.0
    assert d_soc["result"] == "Соцы King A и King B"
    d_soc_list = f.validate_sasha_completion_data(
        {"soc_names": ["King A", "King B"], "cost": "0", "result": "ok"},
        request_kind="issue_soc",
    )
    assert d_soc_list["soc_names"] == ["King A", "King B"]
    assert d_soc_list["soc_name"] == "King A"
    assert d_soc_list["cost"] == 0.0

    c_bm = f.validate_sasha_creation_data({
        "request_kind": "issue_bm",
        "tag": "team-x",
        "target_soc": "King A",
        "ad_accounts_count": 1,
    })
    assert c_bm["target_soc"] == "King A"
    d_bm = f.validate_sasha_completion_data(
        {"bm_id": "BM-1", "cost": 20.5, "result": "BM-1"},
        request_kind="issue_bm",
        creation_data=c_bm,
    )
    assert d_bm["bm_id"] == "BM-1"
    assert d_bm["cost"] == 20.5

    c_fp = f.validate_sasha_creation_data({
        "request_kind": "issue_fan_page",
        "tag": "team-x",
        "target_soc": "King A",
        "ad_accounts_count": 1,
    })
    d_fp = f.validate_sasha_completion_data(
        {"fan_page_ids": "FP-1", "cost": "5,25", "result": "FP-1"},
        request_kind="issue_fan_page",
        creation_data=c_fp,
    )
    assert d_fp["fan_page_ids"] == ["FP-1"]
    assert d_fp["cost"] == 5.25
    fp_lines = "\n".join(f.format_completion_lines(d_fp, request_kind="issue_fan_page"))
    assert "Фан пейдж" in fp_lines
    assert "Cost" in fp_lines and "$5.25" in fp_lines
    assert "Результат" in fp_lines

    # Optional result field: omitting result succeeds cleanly, cost is mandatory.
    d_soc_no_res = f.validate_sasha_completion_data({"soc_names": "King A", "cost": 10}, request_kind="issue_soc")
    assert d_soc_no_res == {"soc_name": "King A", "soc_names": ["King A"], "soc_names_text": "King A", "cost": 10.0}
    soc_lines = "\n".join(f.format_completion_lines(d_soc_no_res, request_kind="issue_soc"))
    assert "Результат" not in soc_lines
    assert "Cost" in soc_lines and "$10" in soc_lines

    # Omitting cost must fail for Sasha request kinds.
    with pytest.raises(ValueError, match="Cost"):
        f.validate_sasha_completion_data({"soc_names": "King A"}, request_kind="issue_soc")
    with pytest.raises(ValueError, match="Cost"):
        f.validate_sasha_completion_data({"bm_id": "BM-1"}, request_kind="issue_bm", creation_data=c_bm)
    with pytest.raises(ValueError, match="Cost"):
        f.validate_sasha_completion_data({"fan_page_ids": "FP-1"}, request_kind="issue_fan_page", creation_data=c_fp)

    with pytest.raises(ValueError):
        f.validate_sasha_creation_data({"request_kind": "issue_bm", "tag": "t", "ad_accounts_count": 1})
    with pytest.raises(ValueError):
        f.validate_sasha_creation_data({"request_kind": "unknown", "tag": "t", "ad_accounts_count": 1})
    with pytest.raises(ValueError):
        f.validate_result_text("   ")



def test_validate_creation_data_with_existing_soc_and_bm():
    data = f.validate_creation_data({
        "tag": "  team-alpha  ",
        "target_soc": "Soc #42",
        "needs_new_soc": False,
        "target_bm": "BM #7",
        "needs_new_bm": False,
        "consumable_type": "log",
        "ad_accounts_count": "5",
        "tz_currency": "UTC+3 USD",
        "priority": "urgent",
        "assigned_operator_tg_id": "999",
        "assigned_operator_name": "Егор",
    })
    assert data == {
        "tag": "team-alpha",
        "target_soc": "Soc #42",
        "needs_new_soc": False,
        "target_bm": "BM #7",
        "needs_new_bm": False,
        "consumable_type": "log",
        "ad_accounts_count": 5,
        "tz_currency": "UTC+3 USD",
        "priority": "urgent",
        "assigned_operator_tg_id": "999",
        "assigned_operator_name": "Егор",
    }


def test_validate_creation_data_needs_new_soc_bm_and_optional_tz():
    data = f.validate_creation_data({
        "tag": "alpha",
        "target_soc": "",
        "needs_new_soc": True,
        "target_bm": "",
        "needs_new_bm": True,
        "consumable_type": "Автик",
        "ad_accounts_count": 3,
        "tz_currency": "",
        "priority": "Обычный",
    })
    assert data["needs_new_soc"] is True
    assert data["target_soc"] == ""
    assert data["needs_new_bm"] is True
    assert data["target_bm"] == ""
    assert data["consumable_type"] == "avtik"
    assert data["priority"] == "normal"
    assert data["tz_currency"] == ""
    assert f.soc_display(data) == "Нужен новый соц"
    assert f.bm_display(data) == "Нужен новый БМ"


@pytest.mark.parametrize("raw, expected", [
    ("avtik", "avtik"),
    ("лог", "log"),
    ("БМ+3", "bm3"),
    ("logs", "logs"),
    ("Автореги", "autoregs"),
])
def test_validate_consumable_type_accepts_current_and_legacy(raw, expected):
    assert f.validate_consumable_type(raw) == expected


def test_validate_consumable_type_rejects_unknown():
    with pytest.raises(ValueError):
        f.validate_consumable_type("unknown")


@pytest.mark.parametrize("bad_count", ["", "0", "-3", "2.5", "abc", True])
def test_validate_ad_accounts_count_rejects_invalid(bad_count):
    with pytest.raises(ValueError):
        f.validate_ad_accounts_count(bad_count)


def test_validate_target_soc_and_bm_required_unless_new():
    with pytest.raises(ValueError):
        f.validate_target_soc("", needs_new_soc=False)
    assert f.validate_target_soc("", needs_new_soc=True) == ("", True)
    with pytest.raises(ValueError):
        f.validate_target_bm("", needs_new_bm=False)
    assert f.validate_target_bm("", needs_new_bm=True) == ("", True)


def test_validate_completion_data_and_cost_parsing():
    data = f.validate_completion_data({
        "soc_name": "  King Soc 9  ",
        "ad_account_cards": [
            {"account_id": "#111", "card_number": "4242 4242 4242 4242"},
            {"account_id": "222", "card_number": "5555-6666-7777-8888"},
        ],
        "cost": "$ 1 250,50",
        "result": "  Кабинеты 111, 222  ",
    })
    assert data == {
        "soc_name": "King Soc 9",
        "ad_account_ids": "111, 222",
        "ad_account_ids_list": ["111", "222"],
        "ad_account_cards": [
            {"account_id": "111", "card_number": "4242424242424242"},
            {"account_id": "222", "card_number": "5555666677778888"},
        ],
        "cost": 1250.5,
        "result": "Кабинеты 111, 222",
    }
    no_result = f.validate_completion_data({
        "soc_name": "King Soc 9",
        "ad_account_cards": [{"account_id": "111", "card_number": "4242424242424242"}],
        "cost": 10,
    })
    assert no_result == {
        "soc_name": "King Soc 9",
        "ad_account_ids": "111",
        "ad_account_ids_list": ["111"],
        "ad_account_cards": [{"account_id": "111", "card_number": "4242424242424242"}],
        "cost": 10.0,
    }
    with pytest.raises(ValueError):
        f.validate_completion_data({"soc_name": "King Soc 9", "ad_account_ids": "111", "cost": 10})
    lines = "\n".join(f.format_completion_lines(no_result))
    assert "Кабинеты и карты" in lines
    assert "4242424242424242" in lines


@pytest.mark.parametrize("bad_cost", ["", "-1", "abc", "NaN", True])
def test_validate_cost_rejects_invalid(bad_cost):
    with pytest.raises(ValueError):
        f.validate_cost(bad_cost)


def test_format_lines_escape_html():
    creation = {
        "tag": "<script>",
        "target_soc": "<b>soc</b>",
        "needs_new_soc": False,
        "target_bm": "<bm>",
        "needs_new_bm": False,
        "consumable_type": "log",
        "ad_accounts_count": 2,
        "tz_currency": "MSK & $",
        "priority": "urgent",
        "assigned_operator_name": "Егор",
    }
    text = "\n".join(f.format_creation_lines(creation))
    assert "<script>" not in text
    assert "&lt;script&gt;" in text
    assert "&lt;bm&gt;" in text
    assert "MSK &amp; $" in text
    assert "Срочный" in text
    assert "лог" in text
    assert "Егор" in text

    done_text = "\n".join(f.format_completion_lines({
        "soc_name": "A & B",
        "ad_account_ids": "<id1>",
        "cost": 42.5,
        "result": "Готово <ok>",
    }, currency="$"))
    assert "A &amp; B" in done_text
    assert "&lt;id1&gt;" in done_text
    assert "$42.5" in done_text
    assert "Готово &lt;ok&gt;" in done_text


def test_parse_ad_account_ids_dedup_and_normalize():
    raw = " #111, 222;\n333   #111\t444, , 222 "
    assert f.parse_ad_account_ids(raw) == ["111", "222", "333", "444"]
    assert f.parse_ad_account_ids("  #  ") == []


def test_validate_sasha_creation_and_completion():
    c_setup = f.validate_sasha_creation_data({
        "request_kind": "issue_setup",
        "tag": "team-x",
        "ad_accounts_count": "3",
        "assigned_operator_tg_id": "888",
        "assigned_operator_name": "Саша",
    })
    assert c_setup["request_kind"] == "issue_setup"
    assert c_setup["ad_accounts_count"] == 3
    assert c_setup["needs_new_soc"] is True
    assert c_setup["priority"] == "normal"

    d_setup = f.validate_sasha_completion_data(
        {
            "soc_name": "King <1>",
            "bm_id": "BM-99",
            "ad_account_cards": [
                {"account_id": "101", "card_number": "4242 4242 4242 4242"},
                {"account_id": "102", "card_number": "5555-6666-7777-8888"},
            ],
            "cost": "120,5",
            "result": "Сетап готов",
        },
        request_kind="issue_setup",
    )
    assert d_setup == {
        "soc_name": "King <1>",
        "bm_id": "BM-99",
        "ad_account_ids": "101, 102",
        "ad_account_ids_list": ["101", "102"],
        "ad_account_cards": [
            {"account_id": "101", "card_number": "4242424242424242"},
            {"account_id": "102", "card_number": "5555666677778888"},
        ],
        "cost": 120.5,
        "result": "Сетап готов",
    }
    setup_lines = "\n".join(f.format_completion_lines(d_setup, request_kind="issue_setup"))
    assert "King &lt;1&gt;" in setup_lines
    assert "BM-99" in setup_lines
    assert "Кабинеты и карты" in setup_lines
    assert "4242424242424242" in setup_lines
    assert "Cost" in setup_lines and "$120.5" in setup_lines

    c_acct = f.validate_sasha_creation_data({
        "request_kind": "issue_account",
        "tag": "team-x",
        "target_soc": "King 1",
        "bm_id": "BM-99",
        "social_account_id": 7,
        "ad_accounts_count": 2,
    })
    assert c_acct["target_soc"] == "King 1"
    assert c_acct["social_account_id"] == 7
    assert c_acct["bm_id"] == "BM-99"

    d_acct = f.validate_sasha_completion_data(
        {
            "ad_account_cards": [
                {"account_id": "#201", "card_number": "4242 4242 4242 4242"},
                {"account_id": "202", "card_number": "5555-6666-7777-8888"},
            ],
            "cost": 30,
        },
        request_kind="issue_account",
        creation_data=c_acct,
    )
    assert d_acct["soc_name"] == "King 1"
    assert d_acct["bm_id"] == "BM-99"
    assert d_acct["ad_account_ids"] == "201, 202"
    assert d_acct["ad_account_ids_list"] == ["201", "202"]
    assert d_acct["ad_account_cards"] == [
        {"account_id": "201", "card_number": "4242424242424242"},
        {"account_id": "202", "card_number": "5555666677778888"},
    ]
    assert d_acct["cost"] == 30.0
    assert "result" not in d_acct
    acct_lines = "\n".join(f.format_completion_lines(d_acct, request_kind="issue_account"))
    assert "Кабинеты и карты" in acct_lines
    assert "201" in acct_lines and "4242424242424242" in acct_lines
    assert "202" in acct_lines and "5555666677778888" in acct_lines
    assert "Cost" in acct_lines and "$30" in acct_lines

    # Missing cost is rejected for issue_account and issue_setup.
    with pytest.raises(ValueError, match="Cost"):
        f.validate_sasha_completion_data(
            {"ad_account_cards": [{"account_id": "201", "card_number": "4242424242424242"}]},
            request_kind="issue_account",
            creation_data=c_acct,
        )
    with pytest.raises(ValueError, match="Cost"):
        f.validate_sasha_completion_data(
            {
                "soc_name": "S",
                "bm_id": "BM-1",
                "ad_account_cards": [{"account_id": "1", "card_number": "4242424242424242"}],
            },
            request_kind="issue_setup",
        )

    # Legacy ad_account_ids without card mapping is rejected for issue_account.
    with pytest.raises(ValueError):
        f.validate_sasha_completion_data({"ad_account_ids": "201, 202", "cost": 10}, request_kind="issue_account", creation_data=c_acct)
    # Duplicate account IDs are rejected.
    with pytest.raises(ValueError):
        f.validate_sasha_completion_data(
            {"ad_account_cards": [
                {"account_id": "201", "card_number": "4242424242424242"},
                {"account_id": "#201", "card_number": "5555666677778888"},
            ], "cost": 10},
            request_kind="issue_account",
            creation_data=c_acct,
        )
    # issue_setup allows omitting result, and requires ad_account_cards pairs and cost.
    setup_no_res = f.validate_sasha_completion_data(
        {
            "soc_name": "S",
            "bm_id": "BM-1",
            "ad_account_cards": [{"account_id": "1", "card_number": "4242424242424242"}],
            "cost": 0,
        },
        request_kind="issue_setup",
    )
    assert "result" not in setup_no_res
    assert setup_no_res["cost"] == 0.0
    with pytest.raises(ValueError):
        f.validate_sasha_completion_data(
            {"soc_name": "S", "bm_id": "BM-1", "ad_account_ids": "1"},
            request_kind="issue_setup",
        )

    with pytest.raises(ValueError):
        f.validate_sasha_creation_data({"request_kind": "issue_account", "tag": "t", "ad_accounts_count": 1})


def test_validate_single_ad_account_id_and_card_number():
    assert f.validate_single_ad_account_id("  #act-101  ") == "act-101"
    for bad_id in ("", "   ", "#", "101, 102", "101 102", "101\n102"):
        with pytest.raises(ValueError):
            f.validate_single_ad_account_id(bad_id)

    assert f.validate_card_number("4242 4242-4242 4242") == "4242424242424242"
    assert f.validate_card_number("1234567890123") == "1234567890123"
    assert f.validate_card_number("1234567890123456789") == "1234567890123456789"
    for bad_card in ("", "1234", "123456789012", "12345678901234567890", "4242abcd42424242"):
        with pytest.raises(ValueError):
            f.validate_card_number(bad_card)

    assert f.parse_ad_account_cards([
        {"account_id": "#A1", "card_number": "4242 4242 4242 4242"},
        {"account_id": "a1", "card_number": "9999999999999999"},
        {"account_id": "B2", "card_number": "5555-6666-7777-8888"},
        "bad-entry",
    ]) == [
        {"account_id": "A1", "card_number": "4242424242424242"},
        {"account_id": "B2", "card_number": "5555666677778888"},
    ]


def test_format_cost_input():
    assert f.format_cost_input(None) == ""
    assert f.format_cost_input(0) == "0"
    assert f.format_cost_input(0.0) == "0"
    assert f.format_cost_input(200.0) == "200"
    assert f.format_cost_input(12.50) == "12.5"
    assert f.format_cost_input(12.34) == "12.34"
    assert f.format_cost_input(1000000.0) == "1000000"


def test_created_by_operator_metadata_preserved_and_formatted():
    data = f.validate_sasha_creation_data({
        "request_kind": "issue_soc",
        "tag": "team-z",
        "ad_accounts_count": 1,
        "assigned_operator_tg_id": "888",
        "assigned_operator_name": "Саша",
        "created_by_operator": True,
        "created_by_operator_tg_id": "888",
        "created_by_operator_name": "Саша",
        "on_behalf_requester_tg_id": "111",
        "on_behalf_requester_name": "Buyer <Z>",
    })
    assert data["created_by_operator"] is True
    assert data["created_by_operator_name"] == "Саша"
    assert data["on_behalf_requester_tg_id"] == "111"
    lines = "\n".join(f.format_creation_lines(data))
    assert "Создано фармером:" in lines
    assert "Саша" in lines
    assert "вне бота" in lines
    assert "Buyer &lt;Z&gt;" in lines
