# Step 5: The market data service

**Goal:** the first real service. It stores candles, calculates the fields, and notices splits.

**More about it:** `docs/04-market-data.md`

## Create

The SQL. Note `ingest`: if past prices changed, a split or bonus happened, and the service asks for the whole history instead of joining two price scales.

**`scout/marketdata/repository.py`**

```python
"""All SQL of the market-data service."""

import asyncio
import json
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any

import pandas as pd
from psycopg import AsyncConnection

from scout.common.contracts import CandleBatch, Holding, Instrument, StockClass, Trade
from scout.common.db import Pool
from scout_sdk import FieldScript
from scout_sdk.fields import compute_features, snapshot_rows

MAX_PRICE_DRIFT = 0.005  # stored and new close of the same day may differ by 0.5%


async def upsert_instruments(pool: Pool, items: list[Instrument]) -> None:
    """The list sent becomes the active universe; stocks that dropped out are kept but inactive."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute("update instruments set active = false")
        await cur.executemany(
            """insert into instruments (symbol, name, instrument_token, tick_size, active)
               values (%s, %s, %s, %s, true)
               on conflict (symbol) do update set name = excluded.name,
                 instrument_token = excluded.instrument_token,
                 tick_size = excluded.tick_size, active = true""",
            [(i.symbol, i.name, i.instrument_token, i.tick_size) for i in items],
        )


async def classify(pool: Pool, items: list[StockClass]) -> int:
    """Sector and size come from different lists, so each one leaves the other as it is."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            "update instruments set sector = coalesce(%s, sector), size = coalesce(%s, size) where symbol = %s",
            [(i.sector, i.size, i.symbol) for i in items],
        )
        return max(cur.rowcount, 0)


async def sync_state(pool: Pool) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            """select i.symbol, i.name, i.instrument_token, max(c.date) as last_date, count(c.date) as candles,
                 (select max(m.at) from minutes m where m.symbol = i.symbol and not m.live) as last_minute
               from instruments i left join candles c using (symbol)
               where i.active group by i.symbol, i.name, i.instrument_token order by i.symbol"""
        )
        return await cur.fetchall()


async def needs_backfill(conn: AsyncConnection[Any], batch: CandleBatch) -> str | None:
    """Kite rewrites past prices after a split or bonus. Appending to the old series would then
    join two different price scales, so compare the overlap and ask for a full reload instead."""
    first = batch.candles[0][0]
    cur = await conn.execute(
        "select date, close from candles where symbol = %s and date >= %s", (batch.symbol, first)
    )
    stored = {r["date"]: r["close"] for r in await cur.fetchall()}
    overlap = [(stored[c[0]], c[4]) for c in batch.candles if c[0] in stored]
    if not overlap:
        return "no overlap with stored candles"
    if any(abs(new / old - 1) > MAX_PRICE_DRIFT for old, new in overlap):
        return "past prices changed (split, bonus or correction)"
    return None


async def ingest(pool: Pool, batch: CandleBatch, scripts: Sequence[FieldScript] = ()) -> dict[str, Any]:
    async with pool.connection() as conn, conn.transaction():
        # Serialise writers of one symbol; other symbols continue in parallel.
        await conn.execute("select pg_advisory_xact_lock(hashtext(%s))", (batch.symbol,))
        if batch.mode == "append" and (reason := await needs_backfill(conn, batch)):
            return {"status": "needs_backfill", "reason": reason}
        if batch.mode == "replace":
            await conn.execute("delete from candles where symbol = %s", (batch.symbol,))
        await conn.execute("create temp table incoming (like candles) on commit drop")
        async with conn.cursor() as cur:
            async with cur.copy(
                "copy incoming (symbol, date, open, high, low, close, volume) from stdin"
            ) as copy:
                for row in batch.candles:
                    await copy.write_row((batch.symbol, *row))
        await conn.execute(
            """insert into candles select * from incoming
               on conflict (symbol, date) do update set open = excluded.open, high = excluded.high,
                 low = excluded.low, close = excluded.close, volume = excluded.volume"""
        )
        stored = await refresh_features(conn, batch.symbol, scripts)
    return {"status": "ok", "snapshots": stored}


async def rebuild(pool: Pool, symbol: str, scripts: Sequence[FieldScript]) -> int:
    """Recalculates the fields of one stock from the stored candles, e.g. after a field script changed."""
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("select pg_advisory_xact_lock(hashtext(%s))", (symbol,))
        return await refresh_features(conn, symbol, scripts)


async def refresh_features(conn: AsyncConnection[Any], symbol: str, scripts: Sequence[FieldScript]) -> int:
    """Recomputes one symbol from its full history. Doing it whole keeps the step repeatable."""
    cur = await conn.execute(
        "select date, open, high, low, close, volume from candles where symbol = %s order by date", (symbol,)
    )
    rows_in = await cur.fetchall()
    if not rows_in:
        return 0
    frame = pd.DataFrame(rows_in)
    frame.index = pd.DatetimeIndex(pd.to_datetime(frame.pop("date")))
    # pandas is CPU work: run it in a thread so other requests are not held up.
    rows = await asyncio.to_thread(lambda: snapshot_rows(compute_features(frame, scripts)).round(4))
    await conn.execute("delete from features where symbol = %s", (symbol,))
    async with conn.cursor() as c, c.copy("copy features (symbol, date, data) from stdin") as copy:
        for day, values in zip(rows.index, rows.to_dict("records"), strict=True):
            clean = {k: (None if pd.isna(v) else v) for k, v in values.items()}
            await copy.write_row((symbol, day.date(), json.dumps(clean)))
    return len(rows)


async def features_as_of(pool: Pool, day: date | None) -> dict[str, Any]:
    """The newest snapshot of each stock on or before `day`. A stock without a snapshot in the
    ten days before that is left out, so suspended stocks do not appear with old prices."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "select max(date) as d from features where %(d)s::date is null or date <= %(d)s", {"d": day}
        )
        row = await cur.fetchone()
        as_of = row["d"] if row else None
        if as_of is None:
            return {"as_of": None, "rows": []}
        cur = await conn.execute(
            """select distinct on (f.symbol) f.symbol, i.name, i.tick_size, i.sector, i.size, f.date, f.data
               from features f join instruments i using (symbol)
               where i.active and f.date <= %s and f.date > %s order by f.symbol, f.date desc""",
            (as_of, as_of - timedelta(days=10)),
        )
        rows = [
            {
                "symbol": r["symbol"], "name": r["name"], "tick_size": r["tick_size"],
                "sector": r["sector"], "size": r["size"] or "", **r["data"],
            }
            for r in await cur.fetchall()
        ]  # fmt: skip
    return {"as_of": as_of, "rows": rows}


async def month_ends(pool: Pool) -> list[date]:
    """The last snapshot date of every completed month."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "select max(date) as d from features group by date_trunc('month', date) order by d"
        )
        return [r["d"] for r in await cur.fetchall()][:-1]


async def replace_holdings(pool: Pool, items: list[Holding]) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute("delete from holdings")
        await cur.executemany(
            "insert into holdings (symbol, quantity, average_price, last_price) values (%s, %s, %s, %s)",
            [(h.symbol, h.quantity, h.average_price, h.last_price) for h in items],
        )


async def holdings(pool: Pool) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute("select * from holdings order by quantity * last_price desc")
        return await cur.fetchall()


async def put_trades(pool: Pool, items: list[Trade]) -> int:
    """The same trade from two files is stored once."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            """insert into trades (trade_id, symbol, day, side, quantity, price) values (%s, %s, %s, %s, %s, %s)
               on conflict do nothing""",
            [(t.trade_id, t.symbol, t.day, t.side, t.quantity, t.price) for t in items],
        )
        return max(cur.rowcount, 0)


async def trades(pool: Pool) -> list[dict[str, Any]]:
    """Oldest first. On one day the purchases come first, because only bought shares can be delivered."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "select symbol, day, side, quantity, price from trades order by day, side, trade_id"
        )
        return await cur.fetchall()
```


Live prices, company accounts and headlines have no history, so they live apart from the candles:

**`scout/marketdata/today.py`**

```python
"""SQL for what has no history: the latest price, company accounts, headlines."""

import json
from typing import Any

from scout.common.contracts import Accounts, HeadlineLabel, NewsItem, Quote
from scout.common.db import Pool

KEEP_NEWS_DAYS = 90


async def put_quotes(pool: Pool, items: list[Quote]) -> int:
    """Stores each price unless a newer one is there. Prices of unknown stocks are ignored."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            """insert into quotes (symbol, price, previous_close, open, at)
               select %s, %s, %s, %s, %s where exists (select 1 from instruments where symbol = %s)
               on conflict (symbol) do update set price = excluded.price, open = excluded.open,
                 previous_close = excluded.previous_close, at = excluded.at
               where quotes.at <= excluded.at""",
            [(q.symbol, q.price, q.previous_close, q.open, q.at, q.symbol) for q in items],
        )
        return max(cur.rowcount, 0)


async def quotes(pool: Pool) -> list[dict[str, Any]]:
    """Only prices of the last ten minutes. An older one is not a live price any more."""
    async with pool.connection() as conn:
        cur = await conn.execute("select * from quotes where at > now() - interval '10 minutes'")
        return await cur.fetchall()


async def put_accounts(pool: Pool, items: list[Accounts]) -> int:
    """Figures from a second file are added to those from the first; the same figure is replaced."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            """insert into accounts (symbol, data, source)
               select %s, %s::jsonb, %s where exists (select 1 from instruments where symbol = %s)
               on conflict (symbol) do update set data = accounts.data || excluded.data,
                 source = excluded.source, imported_at = now()""",
            [(a.symbol, json.dumps(a.data), a.source, a.symbol) for a in items],
        )
        return max(cur.rowcount, 0)


async def accounts(pool: Pool) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute("select symbol, data, source, imported_at::date as imported from accounts")
        return await cur.fetchall()


async def put_news(pool: Pool, items: list[NewsItem]) -> int:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            """insert into news (symbol, title, url, source, published)
               select %s, %s, %s, %s, %s where exists (select 1 from instruments where symbol = %s)
               on conflict (symbol, url, title) do nothing""",
            [(n.symbol, n.title, n.url, n.source, n.published, n.symbol) for n in items],
        )
        added = max(cur.rowcount, 0)
        await cur.execute(
            "delete from news where published < now() - make_interval(days => %s)", (KEEP_NEWS_DAYS,)
        )
        return added


async def unread_news(pool: Pool, limit: int) -> list[dict[str, Any]]:
    """Headlines that the language model has not seen, the newest first. Old ones are not worth a call."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """select id, title from news where kind is null and published > now() - interval '30 days'
               order by published desc limit %s""",
            (limit,),
        )
        return await cur.fetchall()


async def label_news(pool: Pool, items: list[HeadlineLabel]) -> int:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            "update news set kind = %s, serious = %s where id = %s",
            [(n.kind, n.serious, n.id) for n in items],
        )
        return max(cur.rowcount, 0)


async def news(pool: Pool, symbols: list[str], days: int) -> list[dict[str, Any]]:
    """The newest headlines, at most ten for each stock."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """select symbol, title, url, source, published, kind, serious from (
                 select *, row_number() over (partition by symbol order by published desc) as n
                 from news where symbol = any(%s) and published > now() - make_interval(days => %s)) x
               where n <= 10 order by symbol, published desc""",
            (symbols, days),
        )
        return await cur.fetchall()
```


The graphs. `view` works on plain lists: it picks the points of a period and the price that the change is counted from.

**`scout/marketdata/charts.py`**

```python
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
```


**`scout/marketdata/app.py`**

```python
"""Market-data service: owns instruments, candles, features, holdings, live prices, accounts and news."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query
from psycopg.errors import ForeignKeyViolation

from scout.common.config import CommonSettings
from scout.common.contracts import (
    Accounts,
    CandleBatch,
    ChartRange,
    HeadlineLabel,
    Holding,
    Instrument,
    MinuteBatch,
    NewsItem,
    Quote,
    StockClass,
    Symbol,
    Trade,
)
from scout.common.db import make_pool, ping
from scout.common.plugins import PluginHost, watch
from scout.common.service import create_app, require_internal
from scout.marketdata import charts, today
from scout.marketdata import repository as repo

settings = CommonSettings()  # type: ignore[call-arg]
pool = make_pool(settings.database_url)
plugins = PluginHost(settings.plugins_dir, with_strategies=False)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await pool.open()
    await asyncio.to_thread(plugins.refresh)
    task = asyncio.create_task(watch(plugins, settings.plugins_check_seconds))
    yield
    task.cancel()
    await pool.close()


app = create_app("marketdata", lifespan=lifespan, ready=lambda: ping(pool), log_level=settings.log_level)
api = APIRouter(prefix="/v1", dependencies=[Depends(require_internal(settings.internal_token))])


@api.put("/instruments")
async def put_instruments(items: list[Instrument]) -> dict[str, int]:
    if not items:
        raise HTTPException(422, "the universe must not be empty")
    await repo.upsert_instruments(pool, items)
    return {"active": len(items)}


@api.put("/classes")
async def put_classes(items: list[StockClass]) -> dict[str, int]:
    return {"stored": await repo.classify(pool, items)}


@api.get("/sync-state")
async def get_sync_state() -> list[dict[str, Any]]:
    return await repo.sync_state(pool)


@api.put("/candles")
async def put_candles(batch: CandleBatch) -> dict[str, Any]:
    try:
        return await repo.ingest(pool, batch, plugins.current.scripts)
    except ForeignKeyViolation:
        raise HTTPException(404, f"{batch.symbol} is not in the universe") from None


@api.put("/minutes")
async def put_minutes(batch: MinuteBatch) -> dict[str, int]:
    try:
        return {"stored": await charts.put_minutes(pool, batch)}
    except ForeignKeyViolation:
        raise HTTPException(404, f"{batch.symbol} is not in the universe") from None


@api.get("/chart/{symbol}")
async def get_chart(symbol: Symbol, span: ChartRange = Query(default="1y", alias="range")) -> dict[str, Any]:
    if (found := await charts.chart(pool, symbol, span)) is None:
        raise HTTPException(404, f"{symbol} is not in your stock list")
    return found


@api.put("/features/{symbol}")
async def rebuild_features(symbol: Symbol) -> dict[str, int]:
    return {"snapshots": await repo.rebuild(pool, symbol, plugins.current.scripts)}


@api.get("/features")
async def get_features(as_of: date | None = Query(default=None)) -> dict[str, Any]:
    return await repo.features_as_of(pool, as_of)


@api.get("/features/month-ends")
async def get_month_ends() -> list[date]:
    return await repo.month_ends(pool)


@api.put("/holdings")
async def put_holdings(items: list[Holding]) -> dict[str, int]:
    await repo.replace_holdings(pool, items)
    return {"stored": len(items)}


@api.get("/holdings")
async def get_holdings() -> list[dict[str, Any]]:
    return await repo.holdings(pool)


@api.put("/trades")
async def put_trades(items: list[Trade]) -> dict[str, int]:
    return {"new": await repo.put_trades(pool, items)}


@api.get("/trades")
async def get_trades() -> list[dict[str, Any]]:
    return await repo.trades(pool)


# ---------- live prices, company accounts, news ----------
@api.put("/quotes")
async def put_quotes(items: list[Quote]) -> dict[str, int]:
    await charts.add_live(pool, items)
    return {"stored": await today.put_quotes(pool, items)}


@api.put("/accounts")
async def put_accounts(items: list[Accounts]) -> dict[str, int]:
    return {"stored": await today.put_accounts(pool, items)}


@api.put("/news")
async def put_news(items: list[NewsItem]) -> dict[str, int]:
    return {"new": await today.put_news(pool, items)}


@api.get("/news/unread")
async def unread_news(limit: int = Query(default=40, ge=1, le=100)) -> list[dict[str, Any]]:
    return await today.unread_news(pool, limit)


@api.put("/news/labels")
async def label_news(items: list[HeadlineLabel]) -> dict[str, int]:
    return {"stored": await today.label_news(pool, items)}


@api.get("/today")
async def get_today() -> dict[str, Any]:
    """Everything that changes during the day, in one answer."""
    return {"quotes": await today.quotes(pool), "accounts": await today.accounts(pool)}


@api.get("/news")
async def get_news(
    symbol: list[Symbol] = Query(min_length=1, max_length=50), days: int = Query(default=14, ge=1, le=90)
) -> list[dict[str, Any]]:
    return await today.news(pool, symbol, days)


app.include_router(api)
```


**`tests/unit/test_charts.py`**

```python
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
```


**`tests/integration/test_marketdata.py`**

```python
"""SQL and access rights against a real Postgres."""

from datetime import date, timedelta

import psycopg
import pytest

from scout.common.contracts import CandleBatch, Holding, Instrument, StockClass, Trade
from scout.common.db import make_pool
from scout.marketdata import repository as repo
from scout_sdk import FieldScript
from scout_sdk.sample import demo_candles

pytestmark = pytest.mark.integration
END = date(2026, 12, 18)


@pytest.fixture
async def pool(url):
    async with make_pool(url("marketdata")) as p:
        await repo.upsert_instruments(
            p, [Instrument(symbol=s, name=s, instrument_token=i) for i, s in enumerate("AB")]
        )
        async with p.connection() as c:
            await c.execute("truncate candles, features, trades")
        yield p


def batch(symbol, rows, mode):
    return CandleBatch(symbol=symbol, mode=mode, candles=rows)


async def test_load_append_and_read_back(pool):
    rows = demo_candles(1, END, 600)
    assert (await repo.ingest(pool, batch("A", rows[:-3], "replace")))["status"] == "ok"
    assert (await repo.ingest(pool, batch("A", rows[-8:], "append")))["status"] == "ok"
    state = {s["symbol"]: s for s in await repo.sync_state(pool)}
    assert state["A"]["candles"] == 600 and state["A"]["last_date"] == END and state["B"]["last_date"] is None
    f = await repo.features_as_of(pool, None)
    assert f["as_of"] == END and [r["symbol"] for r in f["rows"]] == ["A"]
    assert f["rows"][0]["close"] == rows[-1][4] and f["rows"][0]["sma200"] > 0


async def test_a_split_is_detected_and_nothing_is_written(pool):
    rows = demo_candles(2, END, 400)
    await repo.ingest(pool, batch("A", rows[:-1], "replace"))
    halved = [(d, o / 2, h / 2, lo / 2, c / 2, v * 2) for d, o, h, lo, c, v in rows[-6:]]
    r = await repo.ingest(pool, batch("A", halved, "append"))
    assert r["status"] == "needs_backfill" and "split" in r["reason"]
    assert (await repo.sync_state(pool))[0]["candles"] == 399


async def test_a_gap_is_detected(pool):
    rows = demo_candles(3, END, 400)
    await repo.ingest(pool, batch("A", rows[:-50], "replace"))
    assert (await repo.ingest(pool, batch("A", rows[-5:], "append")))["status"] == "needs_backfill"


async def test_suspended_stock_disappears_and_the_past_stays_reproducible(pool):
    a, b = demo_candles(4, END, 600), demo_candles(5, END - timedelta(days=60), 600)
    await repo.ingest(pool, batch("A", a, "replace"))
    await repo.ingest(pool, batch("B", b, "replace"))
    assert [r["symbol"] for r in (await repo.features_as_of(pool, None))["rows"]] == ["A"]
    past = await repo.features_as_of(pool, END - timedelta(days=90))
    assert [r["symbol"] for r in past["rows"]] == ["A", "B"] and past["as_of"] <= END - timedelta(days=90)
    ends = await repo.month_ends(pool)
    assert len({(d.year, d.month) for d in ends}) == len(ends) and ends == sorted(ends)


async def test_holdings_are_replaced(pool):
    await repo.replace_holdings(
        pool, [Holding(symbol=s, quantity=1, average_price=1, last_price=1) for s in "AB"]
    )
    await repo.replace_holdings(pool, [Holding(symbol="C", quantity=1, average_price=1, last_price=1)])
    assert [h["symbol"] for h in await repo.holdings(pool)] == ["C"]


@pytest.mark.parametrize("role", ["screener", "agents", "gateway", "orders"])
def test_no_service_can_read_another_schema(role, url):
    with (
        psycopg.connect(url(role)) as c,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        c.execute("select * from marketdata.holdings")


async def test_field_scripts_are_stored_and_rebuilt(pool):
    doubled = FieldScript("doubled", "twice the close", lambda c: c["close"] * 2)
    await repo.ingest(pool, batch("A", demo_candles(6, END, 400), "replace"))
    assert "doubled" not in (await repo.features_as_of(pool, None))["rows"][0]
    assert await repo.rebuild(pool, "A", [doubled]) > 50
    row = (await repo.features_as_of(pool, None))["rows"][0]
    assert row["doubled"] == pytest.approx(row["close"] * 2)
    assert await repo.rebuild(pool, "B", [doubled]) == 0  # no candles, nothing to do


async def test_sector_and_size_do_not_overwrite_each_other(pool):
    await repo.ingest(pool, batch("A", demo_candles(7, END, 400), "replace"))
    await repo.classify(
        pool, [StockClass(symbol="A", sector="Power"), StockClass(symbol="UNKNOWN", sector="x1")]
    )
    await repo.classify(pool, [StockClass(symbol="A", size="Mid")])
    row = (await repo.features_as_of(pool, None))["rows"][0]
    assert (row["sector"], row["size"]) == ("Power", "Mid")


async def test_a_trade_is_stored_once(pool):
    t = Trade(trade_id="1", symbol="SOLD-LONG-AGO", day=END, side="sell", quantity=1, price=5)
    first = t.model_copy(update={"trade_id": "9", "side": "buy"})
    assert await repo.put_trades(pool, [t, t, first]) == 2 and await repo.put_trades(pool, [t]) == 0
    assert [x["side"] for x in await repo.trades(pool)] == ["buy", "sell"]
```


**`tests/integration/test_today.py`**

```python
"""Live prices, company accounts and headlines against a real Postgres."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from scout.common.contracts import (
    Accounts,
    CandleBatch,
    HeadlineLabel,
    Instrument,
    MinuteBatch,
    NewsItem,
    Quote,
)
from scout.common.db import make_pool
from scout.marketdata import charts, today
from scout.marketdata import repository as repo
from scout_sdk.sample import demo_candles, demo_minutes

pytestmark = pytest.mark.integration
NOW = datetime.now(UTC)


@pytest.fixture
async def pool(url):
    async with make_pool(url("marketdata")) as p:
        await repo.upsert_instruments(
            p, [Instrument(symbol=s, instrument_token=i) for i, s in enumerate("AB")]
        )
        async with p.connection() as c:
            await c.execute("truncate quotes, accounts, news, minutes, candles, features")
        yield p


def quote(symbol="A", price=100.0, ago=0):
    return Quote(symbol=symbol, price=price, previous_close=99, at=NOW - timedelta(minutes=ago))


async def test_the_newest_price_wins_whatever_the_order(pool):
    assert await today.put_quotes(pool, [quote(price=101), quote("UNKNOWN")]) == 1
    await today.put_quotes(pool, [quote(price=90, ago=2)])
    assert [q["price"] for q in await today.quotes(pool)] == [101]


async def test_old_prices_are_not_live(pool):
    await today.put_quotes(pool, [quote(ago=11)])
    assert await today.quotes(pool) == []


async def test_accounts_of_two_files_are_joined(pool):
    await today.put_accounts(
        pool, [Accounts(symbol="A", source="one.csv", data={"acc_pe": 20, "acc_roe_pct": 9})]
    )
    await today.put_accounts(pool, [Accounts(symbol="A", source="two.csv", data={"acc_pe": 21})])
    (a,) = await today.accounts(pool)
    assert a["data"] == {"acc_pe": 21, "acc_roe_pct": 9} and a["source"] == "two.csv"


async def test_news_is_stored_once_and_forgotten(pool):
    item = {"symbol": "A", "title": "Board meeting", "url": "https://example.com/1", "source": "test"}
    items = [NewsItem(**item, published=NOW), NewsItem(**item, published=NOW)]
    assert await today.put_news(pool, items) == 1 and await today.put_news(pool, items) == 0
    await today.put_news(pool, [NewsItem(**item | {"title": "Old one"}, published=NOW - timedelta(days=91))])
    assert [n["title"] for n in await today.news(pool, ["A", "B"], 90)] == ["Board meeting"]


async def test_each_headline_is_read_once(pool):
    def item(n, days=0):
        return NewsItem(symbol="A", title=f"Headline {n}", url=f"https://example.com/{n}", source="t",
                        published=NOW - timedelta(days=days))  # fmt: skip

    await today.put_news(pool, [item(1), item(2, days=1), item(3, days=40)])
    unread = await today.unread_news(pool, 40)
    assert [n["title"] for n in unread] == ["Headline 1", "Headline 2"]  # the old one is not worth a call
    await today.label_news(pool, [HeadlineLabel(id=unread[0]["id"], kind="results", serious=False)])
    assert [n["title"] for n in await today.unread_news(pool, 40)] == ["Headline 2"]
    await today.put_news(pool, [item(1)])  # imported again: the label stays
    first, second, _ = await today.news(pool, ["A"], 90)
    assert (first["kind"], first["serious"], second["kind"]) == ("results", False, None)


@pytest.mark.parametrize("url", ["javascript:alert(1)", "file:///etc/passwd", 'https://x.y/"onclick'])
def test_links_that_could_do_harm_are_refused(url):
    with pytest.raises(ValidationError):
        NewsItem(symbol="A", title="abc", url=url, source="t", published=NOW)


# ---------- graphs ----------
DAY = datetime(2026, 12, 24, 11, 2, tzinfo=charts.IST)


def live(price, minutes=0, symbol="A", trading=True):
    return Quote(
        symbol=symbol, price=price, previous_close=99, at=DAY + timedelta(minutes=minutes), trading=trading
    )


async def test_live_prices_build_the_graph_of_today(pool):
    for q in (
        live(100),
        live(104, 1),
        live(98, 2),
        live(101, 4),
        live(5, 5, trading=False),
        live(9, symbol="UNKNOWN"),
    ):
        await charts.add_live(pool, [q])
    p = (await charts.chart(pool, "A", "1d"))["points"]
    assert (p["t"], p["o"], p["h"], p["l"], p["c"]) == (
        ["2026-12-24T11:00", "2026-12-24T11:05"],
        [100, 101],
        [104, 101],
        [98, 101],
        [98, 101],
    )
    assert p["v"] == [None, None]


async def test_the_real_prices_replace_the_live_ones(pool):
    await charts.add_live(pool, [live(100), live(500, 5)])
    assert (await repo.sync_state(pool))[0]["last_minute"] is None  # live prices do not count as complete
    rows = demo_candles(1, DAY.date(), 400)
    await repo.ingest(pool, CandleBatch(symbol="A", mode="replace", candles=rows))
    bars = demo_minutes(rows)
    batch = MinuteBatch(symbol="A", first=rows[-5][0], last=rows[-1][0], bars=bars)
    assert await charts.put_minutes(pool, batch) == 375
    await charts.add_live(pool, [live(9999)])  # a late live price changes nothing any more
    v = await charts.chart(pool, "A", "1d")
    assert len(v["points"]["t"]) == 76 and max(v["points"]["h"]) < 9999 and v["price"] == rows[-1][4]
    assert (await repo.sync_state(pool))[0]["last_minute"].astimezone(charts.IST).date() == DAY.date()
    assert await charts.chart(pool, "UNKNOWN", "1d") is None


async def test_old_minutes_are_removed(pool):
    old = DAY - timedelta(days=30)
    for day in (old, DAY):
        bar = (day, 1, 1, 1, 1, 1)
        await charts.put_minutes(pool, MinuteBatch(symbol="A", first=day.date(), last=day.date(), bars=[bar]))
    async with pool.connection() as c:
        assert (await (await c.execute("select count(*) as n from minutes")).fetchone())["n"] == 1
```


## Test this step

```bash test
docker compose -f docker-compose.test.yml up -d --wait
.venv/bin/python -m pytest -q tests/unit/test_charts.py
.venv/bin/python -m pytest -q -m integration tests/integration/test_marketdata.py tests/integration/test_today.py
```

Expected: `21 passed` and then `23 passed`.

## Try it alone

First terminal:

```bash
.venv/bin/python scripts/alone.py db
.venv/bin/python scripts/alone.py marketdata
```

Second terminal:

```bash
.venv/bin/python scripts/alone.py load
.venv/bin/python scripts/alone.py call marketdata GET /v1/sync-state | head -12
.venv/bin/python scripts/alone.py call marketdata GET /v1/holdings | head -12
```

`load` reports `loaded 60 invented stocks` after some seconds. Now call the service without its secret:

```bash
curl -s -o /dev/null -w "%{http_code}\n" localhost:8001/v1/holdings
```

It answers `401`. Only other services know the secret.

The points of a graph. Try `1d`, `5d`, `1m`, `6m`, `1y`, `5y` and `all`:

```bash
.venv/bin/python scripts/alone.py call marketdata GET "/v1/chart/DEMO04?range=5d" | head -24
```

Send a live price and read it back. It disappears ten minutes later, because an old price is not a live one:

```bash
.venv/bin/python scripts/alone.py call marketdata PUT /v1/quotes \
  "[{\"symbol\": \"DEMO01\", \"price\": 1150, \"previous_close\": 1100, \"at\": \"$(date -Is)\"}]"
.venv/bin/python scripts/alone.py call marketdata GET /v1/today
```

**Experiment:** run `load` a second time, then look at the state again. The number of candles is the same.

## If it fails

| You see | Do this |
|---|---|
| `marketdata does not run` | Start it in the other terminal |
| `relation "candles" does not exist` or `password authentication failed` | Run `scripts/alone.py db`. The throwaway database forgets everything when it stops |

## Done

Leave the service running if you like; steps 7, 9 and 11 use it.

```bash
git add . && git commit -m "Step 5: market data"
```
