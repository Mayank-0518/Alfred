"""India time helpers. Store UTC; reason and show in IST (docs/design.md §1)."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def now_utc() -> datetime:
    return datetime.now(UTC)


def now_ist() -> datetime:
    return datetime.now(IST)


def today_ist() -> date:
    return now_ist().date()


def tomorrow_ist() -> date:
    return today_ist() + timedelta(days=1)
