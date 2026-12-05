"""When a routine runs (ADR 0070).

A schedule is a small structured rule, read in the workspace's timezone:

- ``{"frequency": "hourly", "every": 6}``: every 6 hours (at least 1);
- ``{"frequency": "daily", "time": "08:00"}``;
- ``{"frequency": "weekly", "weekdays": [0, 2, 4], "time": "08:00"}``: Monday is 0;
- ``{"frequency": "monthly", "day": 1, "time": "09:00"}``: a day past the month's
  end runs on its last day;
- ``{"frequency": "once", "at": "2026-12-24T09:00"}``: one local moment.

Whoever writes it (a person in the form, an agent filling the fields from
"every weekday at 8") gets it checked here; nothing parses free text.
"""
from __future__ import annotations

import calendar
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

FREQUENCIES = ("hourly", "daily", "weekly", "monthly", "once")
#: Weekdays by name, as an agent may write them (less room for an off-by-one
#: than numbers): Monday is 0.
WEEKDAY_NAMES = {
    name: index
    for index, names in enumerate((
        ("mon", "monday"), ("tue", "tuesday"), ("wed", "wednesday"), ("thu", "thursday"),
        ("fri", "friday"), ("sat", "saturday"), ("sun", "sunday"),
    ))
    for name in names
}


def _weekday(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 6 else None
    if isinstance(value, str):
        return WEEKDAY_NAMES.get(value.strip().lower())
    return None
MIN_EVERY_HOURS = 1
MAX_EVERY_HOURS = 24
_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class ScheduleError(ValueError):
    """The schedule can't be used; the message says why, plainly."""


def _clock(value: Any) -> time:
    if not isinstance(value, str) or not _TIME.match(value):
        raise ScheduleError("Give the time as HH:MM, from 00:00 to 23:59")
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def _ambiguous(naive: datetime, zone: ZoneInfo) -> bool:
    """The local time happens twice (clocks going back) or never (going forward)."""
    first = naive.replace(tzinfo=zone, fold=0).utcoffset()
    second = naive.replace(tzinfo=zone, fold=1).utcoffset()
    return first != second


def normalize(rule: Any, *, tz: str, now: Optional[datetime] = None) -> dict[str, Any]:
    """The rule, checked and with only the fields its frequency uses."""
    if not isinstance(rule, dict):
        raise ScheduleError("The schedule must say how often the routine runs")
    frequency = rule.get("frequency")
    if frequency not in FREQUENCIES:
        raise ScheduleError(f"How often: one of {', '.join(FREQUENCIES)}")
    if frequency == "hourly":
        every = rule.get("every", 1)
        if not isinstance(every, int) or isinstance(every, bool) or not MIN_EVERY_HOURS <= every <= MAX_EVERY_HOURS:
            raise ScheduleError(f"Every 1 to {MAX_EVERY_HOURS} hours")
        return {"frequency": "hourly", "every": every}
    if frequency == "once":
        at = rule.get("at")
        try:
            moment = datetime.fromisoformat(str(at))
        except (TypeError, ValueError) as exc:
            raise ScheduleError("Give the moment as YYYY-MM-DDTHH:MM") from exc
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=ZoneInfo(tz))
        # Kept to the minute, so what is checked is what is stored.
        moment = moment.replace(second=0, microsecond=0)
        if moment <= (now or datetime.now(timezone.utc)):
            raise ScheduleError("That moment has passed")
        local = moment.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%dT%H:%M")
        # Stored as the local time, so it must name one instant: a time the
        # clocks skip, or go through twice, is refused rather than guessed.
        if datetime.fromisoformat(local).replace(tzinfo=ZoneInfo(tz)).astimezone(timezone.utc) != moment.astimezone(timezone.utc) \
                or _ambiguous(datetime.fromisoformat(local), ZoneInfo(tz)):
            raise ScheduleError("The clocks change at that time; pick another")
        return {"frequency": "once", "at": local}
    clock = _clock(rule.get("time"))
    out: dict[str, Any] = {"frequency": frequency, "time": clock.strftime("%H:%M")}
    if frequency == "weekly":
        days = rule.get("weekdays")
        picked = [_weekday(d) for d in days] if isinstance(days, list) else []
        if not picked or any(d is None for d in picked):
            raise ScheduleError("Pick at least one weekday: mon, tue, wed, thu, fri, sat or sun")
        out["weekdays"] = sorted({d for d in picked if d is not None})
    if frequency == "monthly":
        day = rule.get("day")
        if not isinstance(day, int) or isinstance(day, bool) or not 1 <= day <= 31:
            raise ScheduleError("Pick a day of the month from 1 to 31")
        out["day"] = day
    return out


def _local(day: date, clock: time, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, clock).replace(tzinfo=zone)


def next_run(rule: dict[str, Any], *, tz: str, after: datetime) -> Optional[datetime]:
    """The first time the rule runs strictly after `after` (UTC), or None when
    it never runs again (a one-off already past)."""
    zone = ZoneInfo(tz)
    after = after.astimezone(timezone.utc)
    frequency = rule["frequency"]
    if frequency == "hourly":
        # On the hour, at the hours that divide by N counted from local
        # midnight (every 6: 00, 06, 12, 18). Checked hour by hour, so a
        # daylight saving change is never jumped over.
        every = int(rule["every"])
        candidate = after.astimezone(zone).replace(minute=0, second=0, microsecond=0)
        for _ in range(48):
            candidate = (candidate.astimezone(timezone.utc) + timedelta(hours=1)).astimezone(zone)
            if candidate.hour % every == 0:
                return candidate.astimezone(timezone.utc)
        return None
    if frequency == "once":
        moment = datetime.fromisoformat(rule["at"]).replace(tzinfo=zone).astimezone(timezone.utc)
        return moment if moment > after else None
    clock = _clock(rule["time"])
    today = after.astimezone(zone).date()
    for offset in range(0, 400):
        day = today + timedelta(days=offset)
        if frequency == "weekly" and day.weekday() not in rule["weekdays"]:
            continue
        if frequency == "monthly":
            last = calendar.monthrange(day.year, day.month)[1]
            if day.day != min(int(rule["day"]), last):
                continue
        candidate = _local(day, clock, zone).astimezone(timezone.utc)
        if candidate > after:
            return candidate
    return None
