"""Unit tests for department request field validation and formatting."""
from __future__ import annotations

import pytest

from app.services import dept_request_fields as f


def test_validate_creation_data_with_existing_soc():
    data = f.validate_creation_data({
        "tag": "  team-alpha  ",
        "target_soc": "Soc #42",
        "needs_new_soc": False,
        "consumable_type": "logs",
        "ad_accounts_count": "5",
        "tz_currency": "UTC+3 USD",
        "priority": "urgent",
    })
    assert data == {
        "tag": "team-alpha",
        "target_soc": "Soc #42",
        "needs_new_soc": False,
        "consumable_type": "logs",
        "ad_accounts_count": 5,
        "tz_currency": "UTC+3 USD",
        "priority": "urgent",
    }


def test_validate_creation_data_needs_new_soc_and_optional_tz():
    data = f.validate_creation_data({
        "tag": "alpha",
        "target_soc": "",
        "needs_new_soc": True,
        "consumable_type": "Автореги",
        "ad_accounts_count": 3,
        "tz_currency": "",
        "priority": "Обычный",
    })
    assert data["needs_new_soc"] is True
    assert data["target_soc"] == ""
    assert data["consumable_type"] == "autoregs"
    assert data["priority"] == "normal"
    assert data["tz_currency"] == ""
    assert f.soc_display(data) == "Нужен новый соц"


@pytest.mark.parametrize("bad_count", ["", "0", "-3", "2.5", "abc", True])
def test_validate_ad_accounts_count_rejects_invalid(bad_count):
    with pytest.raises(ValueError):
        f.validate_ad_accounts_count(bad_count)


def test_validate_target_soc_required_unless_new_soc():
    with pytest.raises(ValueError):
        f.validate_target_soc("", needs_new_soc=False)
    assert f.validate_target_soc("", needs_new_soc=True) == ("", True)


def test_validate_completion_data_and_cost_parsing():
    data = f.validate_completion_data({
        "soc_name": "  King Soc 9  ",
        "ad_account_ids": "111, 222\n333",
        "cost": "$ 1 250,50",
    })
    assert data == {
        "soc_name": "King Soc 9",
        "ad_account_ids": "111, 222\n333",
        "cost": 1250.5,
    }


@pytest.mark.parametrize("bad_cost", ["", "-1", "abc", "NaN", True])
def test_validate_cost_rejects_invalid(bad_cost):
    with pytest.raises(ValueError):
        f.validate_cost(bad_cost)


def test_format_lines_escape_html():
    creation = {
        "tag": "<script>",
        "target_soc": "<b>soc</b>",
        "needs_new_soc": False,
        "consumable_type": "logs",
        "ad_accounts_count": 2,
        "tz_currency": "MSK & $",
        "priority": "urgent",
    }
    text = "\n".join(f.format_creation_lines(creation))
    assert "<script>" not in text
    assert "&lt;script&gt;" in text
    assert "MSK &amp; $" in text
    assert "Срочный" in text

    done_text = "\n".join(f.format_completion_lines({
        "soc_name": "A & B",
        "ad_account_ids": "<id1>",
        "cost": 42.5,
    }, currency="$"))
    assert "A &amp; B" in done_text
    assert "&lt;id1&gt;" in done_text
    assert "$42.5" in done_text
