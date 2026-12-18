"""Time helpers. Timestamps are stored in UTC; business days are Dubai calendar days."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

DUBAI = ZoneInfo("Asia/Dubai")


def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_aware(value: datetime) -> datetime:
    """Naive datetimes from clients are read as Dubai local time."""
    return value.replace(tzinfo=DUBAI) if value.tzinfo is None else value


def dubai_date(value: datetime) -> date:
    return ensure_aware(value).astimezone(DUBAI).date()


def dubai_today(now: datetime | None = None) -> date:
    return dubai_date(now or utcnow())


def dubai_midnight(day: date) -> datetime:
    return datetime.combine(day, time(0, 0), tzinfo=DUBAI)


def daterange(start: date, days: int) -> list[date]:
    return [start + timedelta(days=offset) for offset in range(days)]
