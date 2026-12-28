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
