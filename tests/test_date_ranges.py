from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import ai
from app.services.finance import spending_summary
from app.utils import date_ranges
from sqlalchemy.dialects import postgresql


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


@pytest.mark.parametrize(
    ("period", "as_of", "expected_start"),
    [
        ("daily", date(2024, 6, 19), date(2024, 6, 19)),
        ("weekly", date(2024, 6, 19), date(2024, 6, 17)),  # Wednesday -> Monday
        ("monthly", date(2024, 6, 19), date(2024, 6, 1)),
        ("yearly", date(2024, 6, 19), date(2024, 1, 1)),
    ],
)
def test_current_calendar_periods_end_on_as_of_date(period, as_of, expected_start):
    assert date_ranges.calendar_date_range(period, as_of) == (expected_start, as_of)


@pytest.mark.parametrize(
    ("period", "as_of", "expected"),
    [
        ("daily", date(2024, 1, 1), (date(2024, 1, 1), date(2024, 1, 1))),
        ("weekly", date(2024, 1, 7), (date(2024, 1, 1), date(2024, 1, 7))),
        ("monthly", date(2024, 1, 1), (date(2024, 1, 1), date(2024, 1, 1))),
        ("monthly", date(2024, 12, 31), (date(2024, 12, 1), date(2024, 12, 31))),
        ("monthly", date(2024, 3, 1), (date(2024, 3, 1), date(2024, 3, 1))),
        ("yearly", date(2024, 1, 1), (date(2024, 1, 1), date(2024, 1, 1))),
        ("yearly", date(2025, 1, 1), (date(2025, 1, 1), date(2025, 1, 1))),
    ],
)
def test_calendar_boundaries(period, as_of, expected):
    assert date_ranges.calendar_date_range(period, as_of) == expected


def test_historical_period_uses_requested_anchor_not_today():
    historical_date = date(2020, 2, 29)
    assert date_ranges.calendar_date_range("monthly", historical_date) == (
        date(2020, 2, 1), historical_date
    )
    assert date_ranges.calendar_date_range("yearly", historical_date) == (
        date(2020, 1, 1), historical_date
    )


@pytest.mark.parametrize(
    ("period", "anchor", "expected"),
    [
        ("week", date(2024, 1, 3), (date(2023, 12, 25), date(2023, 12, 31))),
        ("month", date(2024, 1, 15), (date(2023, 12, 1), date(2023, 12, 31))),
        ("year", date(2024, 1, 15), (date(2023, 1, 1), date(2023, 12, 31))),
    ],
)
def test_previous_period_returns_complete_calendar_period(period, anchor, expected):
    assert date_ranges.previous_calendar_period(period, anchor) == expected


def test_local_today_respects_timezone_near_date_boundary(monkeypatch):
    instant = datetime(2024, 1, 1, 0, 30, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant

    monkeypatch.setattr(date_ranges, "datetime", FrozenDateTime)
    monkeypatch.setattr(
        date_ranges,
        "ZoneInfo",
        lambda name: timezone(
            timedelta(hours=-8) if name == "west" else timedelta(hours=5, minutes=30)
        ),
    )
    assert date_ranges.local_today("west") == date(2023, 12, 31)
    assert date_ranges.local_today("east") == date(2024, 1, 1)


@pytest.mark.anyio
async def test_chatbot_summary_tool_resolves_calendar_period_and_keeps_custom_ranges(monkeypatch):
    summary = SimpleNamespace(model_dump=lambda **kwargs: {"ok": True})
    spending = AsyncMock(return_value=summary)
    monkeypatch.setattr(ai, "spending_summary", spending)

    await ai._run_tool(
        object(), 7, "get_spending_summary", {"period": "monthly", "as_of": "2024-02-29"}
    )
    assert spending.await_args.args[2:] == (date(2024, 2, 1), date(2024, 2, 29))

    await ai._run_tool(
        object(), 7, "get_spending_summary", {"from_date": "2024-01-31", "to_date": "2024-02-01"}
    )
    assert spending.await_args.args[2:] == (date(2024, 1, 31), date(2024, 2, 1))


@pytest.mark.anyio
async def test_chatbot_fast_summary_uses_same_calendar_period_helper(monkeypatch):
    monkeypatch.setattr(ai, "local_today", lambda: date(2024, 6, 19))
    spending = AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kwargs: {
        "from_date": "2024-06-01", "to_date": "2024-06-19", "total_expenses": "0",
        "total_income": "0", "net": "0", "by_category": [],
    }))
    monkeypatch.setattr(ai, "spending_summary", spending)

    reply = await ai._fast_reply(object(), 7, "how much did i spend this month")

    assert spending.await_args.args[2:] == (date(2024, 6, 1), date(2024, 6, 19))
    assert reply[1] == ["get_spending_summary"]


@pytest.mark.anyio
async def test_spending_summary_uses_inclusive_bounds_for_custom_range():
    from unittest.mock import AsyncMock

    db = SimpleNamespace(execute=AsyncMock(side_effect=[_Rows([]), _Rows([])]))

    await spending_summary(db, 9, date(2024, 2, 29), date(2024, 3, 1))

    for call in db.execute.await_args_list:
        sql = str(call.args[0].compile(dialect=postgresql.dialect()))
        assert "transactions.transaction_date >=" in sql
        assert "transactions.transaction_date <=" in sql
        assert 9 in call.args[0].compile(dialect=postgresql.dialect()).params.values()
