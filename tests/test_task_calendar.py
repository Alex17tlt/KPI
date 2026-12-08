from datetime import date
from types import SimpleNamespace as Row

from app.services.task_calendar import task_calendar


def test_calendar_uses_shifted_date_and_block_membership():
    due = date(2024, 2, 29)
    shifted = Row(task=Row(id="monthly:2024-03:demo", date=due, block=1, also_counts=[Row(block=2)]),
                  status="overdue")
    other = Row(task=Row(id="other", date=due, block=1, also_counts=[]), status="pending")
    data = task_calendar("2024-02", date(2024, 3, 1), due.isoformat(), [shifted, other],
                         {shifted.task.id}, 2, "awaiting", ["2024-03"])
    assert data["selected"] == due
    assert data["items"] == [(shifted, "awaiting")]
    assert data["weeks"][0][0] is None
    assert data["weeks"][-1][3]["date"] == due  # Thursday, on the last row
    assert data["weeks"][-1][3]["count"] == 1
    assert data["weeks"][-1][3]["href"] == "?month=2024-02&day=2024-02-29&status=awaiting&block=2#tasks"
    assert data["months"][0] == ("2024-03", "?month=2024-03&status=awaiting&block=2#tasks")
    assert shifted.status == "overdue"  # calendar state never changes the KPI result


def test_historical_month_defaults_to_its_first_day():
    data = task_calendar("2024-02", date(2024, 3, 1), "2024-02-30", [], set(), None, "", [])
    assert data["selected"] == date(2024, 2, 1)
    assert not data["items"]
