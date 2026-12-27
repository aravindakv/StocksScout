"""Prices for the graphs: from one day in steps of five minutes to the whole history.

`view` is plain arithmetic on lists, so that it can be tested without a database.
"""

import calendar
from datetime import date, datetime, timedelta
from datetime import time as clock
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from scout.common.contracts import ChartRange, MinuteBatch, Quote
from scout.common.db import Pool

IST = ZoneInfo("Asia/Kolkata")
OPENS, CLOSES = clock(9, 15), clock(15, 30)
KEEP_DAYS = 15
STEP = timedelta(minutes=5)
MONTHS: dict[str, int] = {"1m": 1, "6m": 6, "1y": 12, "5y": 60}
MANY_DAYS = 1500  # more points than that do not fit on a screen, so they are joined to weeks


class Bar(NamedTuple):
    at: date | datetime  # a trading day, or the start of five minutes in Indian time
    open: float
    high: float
    low: float
    close: float
    volume: int | None


def day_of(b: Bar) -> date:
    return b.at.date() if isinstance(b.at, datetime) else b.at


# ---------- storing ----------
async def put_minutes(pool: Pool, batch: MinuteBatch) -> int:
    """Replaces the prices of the days `first` to `last`. So prices that the live program put together
    disappear as soon as the real ones are there, also on a holiday on which there was no trading."""
    start = datetime.combine(batch.first, clock(0), IST)
    end = datetime.combine(batch.last + timedelta(days=1), clock(0), IST)
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            "delete from minutes where symbol = %s and ((at >= %s and at < %s) or at < %s)",
            (batch.symbol, start, end, end - timedelta(days=KEEP_DAYS)),
        )
        async with conn.cursor() as cur:
            await cur.executemany(
                """insert into minutes (symbol, at, open, high, low, close, volume, live)
                   values (%s, %s, %s, %s, %s, %s, %s, %s)""",
                [(batch.symbol, *b, not batch.complete) for b in batch.bars if start <= b[0] < end],
            )
    return len(batch.bars)


def five_minutes(at: datetime) -> datetime | None:
    """The start of the five minutes that a moment belongs to, or None outside trading hours."""
    local = at.astimezone(IST)
    if not OPENS <= local.time() <= clock(15, 35):
        return None
    start = local.replace(minute=local.minute // 5 * 5, second=0, microsecond=0)
    last = datetime.combine(local.date(), CLOSES, IST) - STEP
    return min(start, last)


async def add_live(pool: Pool, items: list[Quote]) -> int:
    """Joins live prices to steps of five minutes. Only prices of a market that moves count."""
    rows = [
        (q.symbol, at, *[q.price] * 4, q.symbol) for q in items if q.trading and (at := five_minutes(q.at))
    ]
    if not rows:
        return 0
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            """insert into minutes (symbol, at, open, high, low, close, live)
               select %s, %s, %s, %s, %s, %s, true where exists (select 1 from instruments where symbol = %s)
               on conflict (symbol, at) do update set high = greatest(minutes.high, excluded.high),
                 low = least(minutes.low, excluded.low), close = excluded.close
               where minutes.live""",
            rows,
        )
        return max(cur.rowcount, 0)


# ---------- reading ----------
async def chart(pool: Pool, symbol: str, span: ChartRange) -> dict[str, Any] | None:
    async with pool.connection() as conn:
        found = await (
            await conn.execute("select name from instruments where symbol = %s", (symbol,))
        ).fetchone()
        if not found:
            return None
        cur = await conn.execute(
            "select date as at, open, high, low, close, volume from candles where symbol = %s order by date",
            (symbol,),
        )
        days = [Bar(**r) for r in await cur.fetchall()]
        cur = await conn.execute(
            "select at, open, high, low, close, volume from minutes where symbol = %s order by at", (symbol,)
        )
        minutes = [Bar(**r | {"at": r["at"].astimezone(IST)}) for r in await cur.fetchall()]
    return {"symbol": symbol, "name": found["name"], **view(days, minutes, span)}


def join(bars: list[Bar], at: date | datetime) -> Bar:
    known = [b.volume for b in bars if b.volume is not None]
    return Bar(
        at, bars[0].open, max(b.high for b in bars), min(b.low for b in bars), bars[-1].close,
        sum(known) if len(known) == len(bars) else None,
    )  # fmt: skip


def group(bars: list[Bar], key: Any) -> list[list[Bar]]:
    out: list[list[Bar]] = []
    for b in bars:
        if out and key(out[-1][-1]) == key(b):
            out[-1].append(b)
        else:
            out.append([b])
    return out


def months_before(day: date, months: int) -> date:
    y, m = divmod(day.year * 12 + day.month - 1 - months, 12)
    return date(y, m + 1, min(day.day, calendar.monthrange(y, m + 1)[1]))


def view(days: list[Bar], minutes: list[Bar], span: ChartRange) -> dict[str, Any]:
    """The points of one graph, the price it started from, and the change over every period."""
    sessions = [g for g in group(minutes, day_of) if len(g) > 1]
    for g in sessions:  # today, and days that the daily sync has not brought yet
        if not days or day_of(g[0]) > day_of(days[-1]):
            days = [*days, join(g, day_of(g[0]))]
    parts = {s: period(days, sessions, s) for s in ("1d", "5d", *MONTHS, "all")}
    points, base = parts[span]
    price = days[-1].close if days else None
    columns: list[Any] = list(zip(*points, strict=True)) or [()] * 6
    return {
        "range": span,
        "as_of": days[-1].at if days else None,
        "price": price,
        "base": base,
        "unit": "minutes"
        if span in ("1d", "5d")
        else "week"
        if span == "all" and len(days) > MANY_DAYS
        else "day",
        "changes": {
            s: round((price / b - 1) * 100, 2) if b and price else None for s, (_, b) in parts.items()
        },
        # A stock may be younger than the period. Then the graph begins with its first day.
        "shorter": span in MONTHS
        and bool(days)
        and day_of(days[0]) > months_before(day_of(days[-1]), MONTHS[span]),
        "points": {
            "t": [f"{t:%Y-%m-%dT%H:%M}" if isinstance(t, datetime) else t.isoformat() for t in columns[0]],
            **{k: list(columns[i]) for i, k in enumerate("ohlcv", 1)},
        },
    }


def period(days: list[Bar], sessions: list[list[Bar]], span: str) -> tuple[list[Bar], float | None]:
    """The points of a period, and the price that its change is counted from."""
    if not days:
        return [], None
    if span in ("1d", "5d"):
        chosen = sessions[-1 if span == "1d" else -5 :]
        if not chosen:
            return [], None
        before = [d for d in days if day_of(d) < day_of(chosen[0][0])]
        base = before[-1].close if before else chosen[0][0].open
        return [b for g in chosen for b in finished(g, days)], base
    if span == "all":
        joined = [join(g, g[-1].at) for g in group(days, lambda b: b.at.isocalendar()[:2])]
        return (joined if len(days) > MANY_DAYS else days), days[0].close
    start = months_before(day_of(days[-1]), MONTHS[span])
    first = max((i for i, d in enumerate(days) if day_of(d) <= start), default=0)
    return days[first:], days[first].close


def finished(session: list[Bar], days: list[Bar]) -> list[Bar]:
    """NSE's closing price is an average of the last half hour, not the last trade. It gets a point of
    its own at 15:30, so that the graph ends at the price that every other page shows."""
    day = day_of(session[0])
    end = datetime.combine(day, CLOSES, IST)
    if session[-1].at != end - STEP:
        return session  # the day is not over
    close = {day_of(d): d.close for d in days}.get(day, session[-1].close)
    return [*session, Bar(end, close, close, close, close, None)]
