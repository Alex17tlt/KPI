"""Shared pure helpers for request statistics, period bounds, and SVG column charts."""
from __future__ import annotations

import math
import re
import statistics
from datetime import date, datetime, timedelta
from typing import Any, Literal

from app.config import settings
from app.engine.calendar import first_date, last_date, local_date, month_name, shift_month

WEEKDAYS_SHORT = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def _avg(values: list[float]) -> float | None:
    return (sum(values) / len(values)) if values else None


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _bar_path(x: float, y: float, w: float, h: float, r: float = 4.0) -> str:
    """SVG path for a vertical column with rounded top corners and square baseline."""
    if h <= 0 or w <= 0:
        return ""
    rr = min(r, w / 2.0, h)
    x2 = x + w
    y2 = y + h
    return (
        f"M {x:.1f} {y2:.1f} "
        f"L {x:.1f} {y + rr:.1f} "
        f"Q {x:.1f} {y:.1f} {x + rr:.1f} {y:.1f} "
        f"L {x2 - rr:.1f} {y:.1f} "
        f"Q {x2:.1f} {y:.1f} {x2:.1f} {y + rr:.1f} "
        f"L {x2:.1f} {y2:.1f} Z"
    )


def _nice_ceiling(max_val: float, steps: int = 4) -> tuple[float, float]:
    """Return (axis_max, step) rounded to clean ticks."""
    if max_val <= 0:
        return float(steps), 1.0
    raw = max_val / steps
    mag = 10 ** math.floor(math.log10(raw))
    frac = raw / mag
    if frac <= 1:
        nice_step = 1 * mag
    elif frac <= 2:
        nice_step = 2 * mag
    elif frac <= 5:
        nice_step = 5 * mag
    else:
        nice_step = 10 * mag
    return nice_step * steps, nice_step


def _chart_axis(max_val: float, *, unit: str = "", as_hours: bool = False) -> tuple[float, list[dict[str, Any]]]:
    axis_max, step = _nice_ceiling(max_val, steps=4)
    plot_top, plot_bottom = 20.0, 186.0
    plot_h = plot_bottom - plot_top
    ticks: list[dict[str, Any]] = []
    for i in range(5):
        val = step * i
        y = plot_bottom - (val / axis_max) * plot_h if axis_max else plot_bottom
        if as_hours:
            hrs = val / 3600.0
            label = "0" if val == 0 else (f"{int(round(hrs))} ч" if abs(hrs - round(hrs)) < 0.05 else f"{hrs:.1f} ч")
        elif unit == "min":
            mins = val / 60.0
            label = "0" if val == 0 else f"{int(round(mins))} м"
        else:
            label = str(int(round(val)))
        ticks.append({"val": val, "y": round(y, 1), "label": label})
    return axis_max, ticks


def _days_ru(n: int) -> str:
    rem100 = abs(n) % 100
    rem10 = abs(n) % 10
    if 11 <= rem100 <= 14:
        return f"{n} дней"
    if rem10 == 1:
        return f"{n} день"
    if 2 <= rem10 <= 4:
        return f"{n} дня"
    return f"{n} дней"


def _build_column_chart(
    buckets: list[dict[str, Any]],
    value_key: str,
    *,
    kind: Literal["count", "duration"],
    ref_line_val: float | None = None,
) -> dict[str, Any]:
    """Compute SVG coordinates for a single-axis column chart (bar width capped at 24px)."""
    svg_w, svg_h = 720.0, 220.0
    left, right, top, bottom = 52.0, 706.0, 20.0, 186.0
    plot_w = right - left
    plot_h = bottom - top

    raw_vals = [float(b[value_key] or 0.0) for b in buckets]
    max_raw = max(raw_vals, default=0.0)
    if ref_line_val is not None:
        max_raw = max(max_raw, float(ref_line_val))

    if kind == "duration":
        as_hours = max_raw >= 3 * 3600
        unit = "" if as_hours else "min"
        axis_max, ticks = _chart_axis(max(max_raw, 60.0 if max_raw > 0 else 3600.0), unit=unit, as_hours=as_hours)
    else:
        axis_max, ticks = _chart_axis(max(max_raw, 4.0), unit="")

    n = max(1, len(buckets))
    slot_w = plot_w / n
    bar_w = min(24.0, max(4.0, slot_w * 0.62))
    label_every = 1 if n <= 12 else (2 if n <= 24 else 5)

    peak_idx = -1
    peak_val = 0.0
    if any(v > 0 for v in raw_vals):
        for idx, v in enumerate(raw_vals):
            if v > peak_val:
                peak_val = v
                peak_idx = idx

    bars: list[dict[str, Any]] = []
    for idx, b in enumerate(buckets):
        val = raw_vals[idx]
        cx = left + slot_w * (idx + 0.5)
        bx = cx - bar_w / 2.0
        bh = (val / axis_max) * plot_h if (axis_max > 0 and val > 0) else 0.0
        if 0 < bh < 2.0:
            bh = 2.0
        by = bottom - bh
        show_x = (idx % label_every == 0) or (idx == n - 1 and (idx % label_every) >= label_every // 2 + 1)
        bars.append({
            **b,
            "val": val,
            "x": round(bx, 1),
            "y": round(by, 1),
            "w": round(bar_w, 1),
            "h": round(bh, 1),
            "cx": round(cx, 1),
            "hit_x": round(left + slot_w * idx, 1),
            "hit_w": round(slot_w, 1),
            "path": _bar_path(bx, by, bar_w, bh, r=4.0),
            "show_x": show_x,
            "show_peak": idx == peak_idx and val > 0,
        })

    ref_y: float | None = None
    if ref_line_val is not None and ref_line_val > 0 and axis_max > 0:
        ref_y = round(bottom - (ref_line_val / axis_max) * plot_h, 1)

    return {
        "svg_w": int(svg_w),
        "svg_h": int(svg_h),
        "left": left,
        "right": right,
        "top": top,
        "bottom": bottom,
        "ticks": ticks,
        "bars": bars,
        "has_data": any(v > 0 for v in raw_vals),
        "ref_y": ref_y,
        "ref_val": ref_line_val,
    }


def _parse_iso_date(raw: str | None) -> date | None:
    value = (raw or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _range_label(start_day: date, end_inclusive: date) -> str:
    if start_day == end_inclusive:
        return f"{start_day:%d.%m.%Y}"
    month = start_day.strftime("%Y-%m")
    if start_day.day == 1 and end_inclusive == last_date(month) and start_day.month == end_inclusive.month:
        return f"{month_name(month)} {month[:4]}"
    if start_day.year == end_inclusive.year:
        return f"{start_day:%d.%m} — {end_inclusive:%d.%m.%Y}"
    return f"{start_day:%d.%m.%Y} — {end_inclusive:%d.%m.%Y}"


def _shift_range(start_day: date, end_inclusive: date, direction: int) -> tuple[date, date]:
    month = start_day.strftime("%Y-%m")
    if start_day.day == 1 and end_inclusive == last_date(month) and start_day.month == end_inclusive.month:
        shifted = shift_month(month, direction)
        return first_date(shifted), last_date(shifted)
    span = (end_inclusive - start_day).days + 1
    delta = timedelta(days=span * direction)
    return start_day + delta, end_inclusive + delta


def _bounds_payload(
    period: str,
    start_day: date,
    end_day: date,
    input_value: str,
    input_type: str,
) -> dict[str, Any]:
    end_inclusive = end_day - timedelta(days=1)
    prev_from, prev_to = _shift_range(start_day, end_inclusive, -1)
    next_from, next_to = _shift_range(start_day, end_inclusive, 1)
    n_days = (end_day - start_day).days
    if n_days <= 1:
        bucket_unit = "hour"
    elif n_days <= 45:
        bucket_unit = "day"
    else:
        bucket_unit = "week"
    return {
        "period": period,
        "start_day": start_day,
        "end_day": end_day,
        "date_from": start_day.isoformat(),
        "date_to": end_inclusive.isoformat(),
        "input_value": input_value,
        "input_type": input_type,
        "prev_ref": prev_from.isoformat(),
        "next_ref": next_from.isoformat(),
        "prev_from": prev_from.isoformat(),
        "prev_to": prev_to.isoformat(),
        "next_from": next_from.isoformat(),
        "next_to": next_to.isoformat(),
        "range_label": _range_label(start_day, end_inclusive),
        "bucket_unit": bucket_unit,
    }


def _parse_period_bounds(
    period: str,
    ref_date: str | None,
    month_hint: str | None,
    now: datetime,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Resolve a day/week/month/custom range into inclusive dates and chart metadata."""
    zone_name = settings.TIMEZONE
    today = local_date(now, zone_name)
    start = _parse_iso_date(date_from)
    end = _parse_iso_date(date_to)
    if start or end:
        start = start or end
        end = end or start
        assert start is not None and end is not None
        if start > end:
            start, end = end, start
        return _bounds_payload("range", start, end + timedelta(days=1), start.isoformat(), "date")

    norm_period = period if period in ("day", "week", "month") else "month"
    raw_ref = (ref_date or "").strip()

    if norm_period == "month":
        if re.match(r"^\d{4}-(0[1-9]|1[0-2])", raw_ref):
            m = raw_ref[:7]
        elif month_hint and re.match(r"^\d{4}-(0[1-9]|1[0-2])$", month_hint):
            m = month_hint
        else:
            m = today.strftime("%Y-%m")
        start_day = first_date(m)
        end_day = last_date(m) + timedelta(days=1)
        return _bounds_payload(norm_period, start_day, end_day, m, "month")

    anchor = today
    parsed_ref = _parse_iso_date(raw_ref)
    if parsed_ref is not None:
        anchor = parsed_ref
    elif re.match(r"^\d{4}-(0[1-9]|1[0-2])$", raw_ref):
        anchor = first_date(raw_ref)

    if norm_period == "week":
        start_day = anchor - timedelta(days=anchor.weekday())
        end_day = start_day + timedelta(days=7)
        return _bounds_payload(norm_period, start_day, end_day, start_day.isoformat(), "date")

    start_day = anchor
    end_day = anchor + timedelta(days=1)
    return _bounds_payload(norm_period, start_day, end_day, start_day.isoformat(), "date")


def build_time_buckets(
    start_day: date,
    end_day: date,
    bucket_unit: str,
    zone: Any,
) -> tuple[list[tuple[Any, str, str]], Any]:
    """Return `(bucket_defs, bucket_key_fn)` for hour/day/week granularity."""
    if bucket_unit == "hour":
        bucket_defs = [
            (h, f"{h:02d}", f"{start_day:%d.%m} {h:02d}:00–{h:02d}:59")
            for h in range(24)
        ]

        def bucket_key(ts_val: float) -> int:
            return datetime.fromtimestamp(ts_val, tz=zone).hour
    elif bucket_unit == "week":
        bucket_defs = []
        week_start = start_day - timedelta(days=start_day.weekday())
        last_day = end_day - timedelta(days=1)
        while week_start <= last_day:
            week_end = week_start + timedelta(days=6)
            bucket_defs.append((
                week_start.isoformat(),
                f"{week_start:%d.%m}",
                f"{week_start:%d.%m} — {week_end:%d.%m.%Y}",
            ))
            week_start += timedelta(days=7)

        def bucket_key(ts_val: float) -> str:
            day = datetime.fromtimestamp(ts_val, tz=zone).date()
            return (day - timedelta(days=day.weekday())).isoformat()
    else:
        n_days = (end_day - start_day).days
        bucket_defs = []
        for offset in range(n_days):
            d = start_day + timedelta(days=offset)
            label = WEEKDAYS_SHORT[d.weekday()] if n_days <= 7 else str(d.day)
            full_label = (
                f"{WEEKDAYS_SHORT[d.weekday()]}, {d:%d.%m}" if n_days <= 7 else f"{d:%d.%m.%Y}"
            )
            bucket_defs.append((d.isoformat(), label, full_label))

        def bucket_key(ts_val: float) -> str:
            return datetime.fromtimestamp(ts_val, tz=zone).date().isoformat()

    return bucket_defs, bucket_key


def month_picker_state(month: str, requests_view: dict[str, Any] | None = None) -> dict[str, str]:
    """Header picker values: request range when present, otherwise the KPI month."""
    if requests_view:
        return {
            "date_from": requests_view["date_from"],
            "date_to": requests_view["date_to"],
            "range_label": requests_view["range_label"],
            "prev_from": requests_view["prev_from"],
            "prev_to": requests_view["prev_to"],
            "next_from": requests_view["next_from"],
            "next_to": requests_view["next_to"],
        }
    start_day = first_date(month)
    end_inclusive = last_date(month)
    payload = _bounds_payload("month", start_day, end_inclusive + timedelta(days=1), month, "month")
    return {
        "date_from": payload["date_from"],
        "date_to": payload["date_to"],
        "range_label": payload["range_label"],
        "prev_from": payload["prev_from"],
        "prev_to": payload["prev_to"],
        "next_from": payload["next_from"],
        "next_to": payload["next_to"],
    }


def month_bounds_ts(month: str) -> tuple[float, float]:
    from app.engine.calendar import tz

    zone = tz(settings.TIMEZONE)
    start_d = first_date(month)
    end_d = last_date(month) + timedelta(days=1)
    start_ts = datetime(start_d.year, start_d.month, start_d.day, tzinfo=zone).timestamp()
    end_ts = datetime(end_d.year, end_d.month, end_d.day, tzinfo=zone).timestamp()
    return start_ts, end_ts
