"""Indian-market civil dates, independent of the host clock's time zone.

Store actual instants as aware UTC; convert to Asia/Kolkata only for Indian
session dates, scheduling, or presentation. Foreign-market native dates
remain source-specific.
"""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def india_today(now: datetime | None = None) -> date:
    instant = now if now is not None else datetime.now(timezone.utc)
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("Indian market date requires a timezone-aware instant")
    return instant.astimezone(IST).date()


def india_day_bounds_utc(first: date, end_exclusive: date) -> tuple[str, str]:
    if first >= end_exclusive:
        raise ValueError("Indian calendar window must be increasing")
    return tuple(datetime.combine(day,time.min,tzinfo=IST).astimezone(timezone.utc)
                 .isoformat(timespec="seconds") for day in (first,end_exclusive))
