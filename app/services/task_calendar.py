"""Presentation-only calendar for the selected month's recurring KPI tasks."""
from calendar import Calendar
from collections import Counter, defaultdict
from datetime import date
from urllib.parse import urlencode

from app.engine import month_of, parse_date
from app.engine.calendar import first_date


STATUS_OPTIONS = (("", "Все"), ("awaiting", "На проверке"), ("violation", "Нарушения"),
                  ("overdue", "Просрочено"), ("pending", "Ожидается"), ("done", "Сдано"))


def task_calendar(month: str, today: date, day: str | None, results, awaiting_ids: set[str],
                  block: int | None, status: str, months: list[str]):
    if status not in dict(STATUS_OPTIONS):
        status = ""
    try:
        selected = parse_date(day)
    except ValueError:
        selected = None
    if selected is None or month_of(selected) != month:
        selected = today if month_of(today) == month else first_date(month)

    counts = Counter()
    by_day = defaultdict(list)
    for r in results:
        task = r.task
        if block is not None and task.block != block and not any(a.block == block for a in task.also_counts):
            continue
        display_status = "awaiting" if task.id in awaiting_ids else r.status
        counts[display_status] += 1
        counts[""] += 1
        if not status or status == display_status:
            by_day[task.date].append((r, display_status))

    def href(*, target_month=month, target_day=selected, target_status=status, target_block=block):
        params = {"month": target_month}
        if target_day is not None:
            params["day"] = target_day.isoformat()
        if target_status:
            params["status"] = target_status
        if target_block is not None:
            params["block"] = target_block
        return "?" + urlencode(params) + "#tasks"

    first = first_date(month)
    weeks = [[None if d.month != first.month else {
        "date": d, "count": len(by_day.get(d, ())), "href": href(target_day=d),
    } for d in week] for week in Calendar().monthdatescalendar(first.year, first.month)]
    return {"selected": selected, "today": today, "weeks": weeks, "items": by_day.get(selected, ()),
            "filters": [(label, counts[key], href(target_status=key), key == status)
                        for key, label in STATUS_OPTIONS],
            "clear_block": href(target_block=None) if block is not None else None,
            "months": [(m, href(target_month=m, target_day=None)) for m in sorted({month, *months}, reverse=True)]}
