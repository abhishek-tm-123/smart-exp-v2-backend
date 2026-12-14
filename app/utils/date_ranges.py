from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.core.config import settings


def local_today(timezone_name: str | None = None) -> date:
    """Return today's date in the configured financial timezone."""
    zone_name = timezone_name or settings.FINANCIAL_TIMEZONE
    zone = timezone.utc if zone_name in {"UTC", "Etc/UTC", "Z"} else ZoneInfo(zone_name)
    return datetime.now(zone).date()


def calendar_date_range(period: str, as_of: date | None = None) -> tuple[date, date]:
    """Return a calendar period's start through the requested date, inclusively."""
    end = as_of or local_today()
    normalized = period.strip().lower()
    if normalized in {"daily", "day", "today"}:
        return end, end
    if normalized in {"weekly", "week", "this week"}:
        return end - timedelta(days=end.weekday()), end
    if normalized in {"monthly", "month", "this month"}:
        return end.replace(day=1), end
    if normalized in {"yearly", "year", "this year"}:
        return end.replace(month=1, day=1), end
    raise ValueError("period must be daily, weekly, monthly, or yearly")


def previous_calendar_period(period: str, as_of: date | None = None) -> tuple[date, date]:
    """Return the complete previous calendar day, week, month, or year."""
    end = as_of or local_today()
    normalized = period.strip().lower()
    if normalized in {"daily", "day", "yesterday"}:
        previous = end - timedelta(days=1)
        return previous, previous
    if normalized in {"weekly", "week"}:
        current_monday = end - timedelta(days=end.weekday())
        return current_monday - timedelta(days=7), current_monday - timedelta(days=1)
    if normalized in {"monthly", "month"}:
        first_this_month = end.replace(day=1)
        previous_month_end = first_this_month - timedelta(days=1)
        return previous_month_end.replace(day=1), previous_month_end
    if normalized in {"yearly", "year"}:
        return date(end.year - 1, 1, 1), date(end.year - 1, 12, 31)
    raise ValueError("period must be daily, weekly, monthly, or yearly")
