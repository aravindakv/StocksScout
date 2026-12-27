"""The arithmetic of the graphs, without a database."""

from datetime import date, datetime, timedelta

import pytest

from scout.common.contracts import MinuteBatch
from scout.marketdata.charts import IST, Bar, five_minutes, months_before, view
from scout_sdk.sample import demo_candles, demo_minutes

END = date(2026, 12, 24)


def days(count=2000, end=END, price=lambda n: 100.0 + n):
    """One bar for each calendar day. The last closes at price(count - 1)."""
    return [
        Bar(end - timedelta(days=count - 1 - n), price(n), price(n) + 1, price(n) - 1, price(n), 10)
        for n in range(count)
    ]


def minutes(day, prices, start=(9, 15)):
    first = datetime(day.year, day.month, day.day, *start, tzinfo=IST)
    return [Bar(first + timedelta(minutes=5 * n), p, p + 1, p - 1, p, 5) for n, p in enumerate(prices)]


@pytest.mark.parametrize(
    ("day", "months", "expected"),
    [
        ("2026-12-24", 1, "2026-11-24"),
        ("2026-03-31", 1, "2026-02-28"),
        ("2024-03-31", 1, "2024-02-29"),
        ("2026-01-15", 60, "2021-01-15"),
        ("2026-06-30", 6, "2025-12-30"),
    ],
)
def test_months_before(day, months, expected):
    assert months_before(date.fromisoformat(day), months) == date.fromisoformat(expected)


def test_the_change_counts_from_the_price_at_the_start():
    v = view(days(), [], "1m")
    assert v["points"]["t"][0] == "2026-11-24" and v["points"]["t"][-1] == "2026-12-24"
    first, last = v["points"]["c"][0], v["points"]["c"][-1]
    assert (
        v["base"] == first and v["changes"]["1m"] == round((last / first - 1) * 100, 2) and not v["shorter"]
    )


def test_a_period_that_starts_on_a_holiday_uses_the_last_price_before_it():
    bars = [b for b in days() if b.at != date(2026, 11, 24)]
    assert view(bars, [], "1m")["points"]["t"][0] == "2026-11-23"


def test_a_young_stock_says_that_the_period_is_shorter():
    v = view(days(100), [], "1y")
    assert v["shorter"] and v["base"] == 100 and len(v["points"]["t"]) == 100
    assert not view(days(100), [], "all")["shorter"]


def test_a_long_history_is_joined_to_weeks_without_losing_extremes():
    bars = days(3000)
    bars[1000] = bars[1000]._replace(high=9999.0)
    v = view(bars, [], "all")
    assert v["unit"] == "week" and len(v["points"]["t"]) < 450 and max(v["points"]["h"]) == 9999
    assert v["points"]["c"][-1] == bars[-1].close and sum(v["points"]["v"]) == 30_000
    assert view(days(1000), [], "all")["unit"] == "day"


def test_one_day_is_compared_with_the_close_before():
    yesterday, today = END - timedelta(days=1), END
    bars = minutes(yesterday, [50] * 75) + minutes(today, [110] * 75)
    v = view(days(), bars, "1d")
    assert v["points"]["t"][0] == "2026-12-24T09:15" and v["base"] == days()[-2].close
    # The official closing price of the day stands at 15:30, whatever the last trade was.
    assert (
        v["points"]["t"][-1] == "2026-12-24T15:30" and v["points"]["c"][-1] == days()[-1].close == v["price"]
    )
    assert v["changes"]["1d"] == round((v["price"] / v["base"] - 1) * 100, 2)


def test_five_days_are_trading_days():
    bars = [b for n in (9, 8, 7, 3, 2, 1, 0) for b in minutes(END - timedelta(days=n), [100, 101])]
    v = view(days(), bars, "5d")
    assert sorted({t[:10] for t in v["points"]["t"]}) == [
        "2026-12-17",
        "2026-12-21",
        "2026-12-22",
        "2026-12-23",
        "2026-12-24",
    ]
    assert v["base"] == next(d.close for d in days() if d.at == date(2026, 12, 16))


def test_today_joins_the_daily_graphs_before_the_evening_sync():
    known = days(end=END - timedelta(days=1))
    v = view(known, minutes(END, [200, 190, 215]), "1m")
    assert v["points"]["t"][-1] == "2026-12-24" and v["price"] == 215
    assert (v["points"]["o"][-1], v["points"]["h"][-1], v["points"]["l"][-1]) == (200, 216, 189)
    assert (
        view(known, minutes(END, [200, 190, 215]), "1d")["points"]["t"][-1] == "2026-12-24T09:25"
    )  # still open


def test_without_prices_nothing_breaks():
    v = view([], [], "1y")
    assert v["points"]["t"] == [] and v["price"] is None and set(v["changes"].values()) == {None}
    v = view(days(), [], "1d")
    assert v["points"]["c"] == [] and v["changes"]["1d"] is None and v["changes"]["1y"] is not None


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        ("09:14", None),
        ("09:15", "09:15"),
        ("11:03", "11:00"),
        ("15:29", "15:25"),
        ("15:30", "15:25"),
        ("16:00", None),
    ],
)
def test_live_prices_belong_to_five_minutes(moment, expected):
    at = datetime.fromisoformat(f"2026-12-24T{moment}:20+05:30")
    got = five_minutes(at)
    assert (got and f"{got:%H:%M}") == expected


def test_a_time_without_zone_is_refused():
    row = ("2026-12-24T09:15:00", 1, 1, 1, 1, 1)
    with pytest.raises(ValueError, match="timezone"):
        MinuteBatch(symbol="A", first=END, last=END, bars=[row])


def test_invented_minutes_fit_the_invented_days():
    candles = demo_candles(3, END, 30)
    bars = demo_minutes(candles)
    assert len(bars) == 375 and MinuteBatch(symbol="A", first=candles[-5][0], last=END, bars=bars)
    _, o, h, lo, c, _ = candles[-1]
    assert (
        bars[-75][1] == o
        and bars[-1][4] == c
        and max(b[2] for b in bars[-75:]) <= h
        and min(b[3] for b in bars[-75:]) >= lo
    )
