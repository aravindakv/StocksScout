# 04 Market data

This service stores daily candles and turns them into **fields**: one row of numbers per stock, such as `rsi14` or `pct_from_ath`. Strategies and your own criteria only ever look at these fields, which keeps them short and fast.

## 1. The fields

**`scout_sdk/fields.py`**

```python
"""Turns daily candles into the fields that strategies filter on, and lets plug-ins add more.

Rules for this file:
  * Row t may use candles up to and including t, never later ones (tests enforce it).
  * Percentages are in percent: 5.0 means 5%.
  * A value without enough history is NaN, and a NaN never matches a criterion.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass

import numpy as np
import pandas as pd

# field name -> meaning. The API, the web page and the planner agent all read this table.
FIELDS: dict[str, str] = {
    "close": "Closing price, ₹",
    "change_pct": "Change from the previous close, %",
    "volume": "Shares traded",
    "turnover_cr_20d": "Average daily traded value over 20 sessions, ₹ crore",
    "vol_ratio_20d": "Volume divided by the average of the previous 20 sessions",
    "sma20": "20-day simple moving average",
    "sma50": "50-day simple moving average",
    "sma200": "200-day simple moving average",
    "pct_from_sma50": "Close relative to the 50-day average, %",
    "pct_from_sma200": "Close relative to the 200-day average, %",
    "sma200_slope_20d": "Change in the 200-day average over 20 sessions, %",
    "sessions_below_sma200": "Consecutive sessions closed below the 200-day average (0 if above)",
    "sessions_above_sma200": "Consecutive sessions closed at or above the 200-day average (0 if below)",
    "sessions_since_golden_cross": "Sessions since the 50-day average last crossed above the 200-day",
    "rsi14": "Relative strength index, 14 sessions (Wilder)",
    "macd": "MACD line (12, 26)",
    "macd_signal": "MACD signal line (9)",
    "sessions_since_macd_cross": "Sessions since MACD last crossed above its signal line",
    "atr_pct": "Average true range, 14 sessions, % of close",
    "bb_width": "Bollinger band width (20, 2), % of the 20-day average",
    "bb_width_rank_126d": "Percentile of the band width within the last 126 sessions, 0-100",
    "zscore_20d": "Distance of close from its 20-day average, in standard deviations",
    "donchian_high_20d": "Highest high of the previous 20 sessions",
    "high_52w": "Highest high of the last 252 sessions",
    "low_52w": "Lowest low of the last 252 sessions",
    "pct_from_52w_high": "Close relative to the 52-week high, % (0 or negative)",
    "pct_from_52w_low": "Close relative to the 52-week low, % (0 or positive)",
    "ath": "Highest high in the stored history",
    "pct_from_ath": "Close relative to the all-time high, % (0 or negative)",
    "sessions_since_ath": "Sessions since the all-time high was set",
    "ret_5d": "Return over 5 sessions, %",
    "ret_21d": "Return over 21 sessions, %",
    "ret_63d": "Return over 63 sessions, %",
    "ret_252d": "Return over 252 sessions, %",
    "mom_12_1": "Return from 252 to 21 sessions ago, %",
    "volatility_63d": "Annualised volatility of daily returns over 63 sessions, %",
    "history_sessions": "Number of candles stored for this stock",
}


@dataclass(frozen=True)
class FieldScript:
    """An extra field from a plug-in: one value per candle, calculated from the candles so far."""

    name: str
    meaning: str
    compute: Callable[[pd.DataFrame], pd.Series]


def field(name: str, meaning: str) -> Callable[[Callable[[pd.DataFrame], pd.Series]], FieldScript]:
    def wrap(fn: Callable[[pd.DataFrame], pd.Series]) -> FieldScript:
        return FieldScript(name, meaning, fn)

    return wrap


def _streak(condition: pd.Series) -> pd.Series:
    """Length of the current run of True, per row."""
    groups = (~condition).cumsum()
    return condition.astype(int).groupby(groups).cumsum()


def _since(event: pd.Series) -> pd.Series:
    """Sessions since the event was last True (0 on the day itself, NaN if it never was)."""
    position = pd.Series(np.arange(len(event), dtype=float), index=event.index)
    return position - position.where(event).ffill()


def _crossed_above(a: pd.Series, b: pd.Series) -> pd.Series:
    return (a > b) & (a.shift(1) <= b.shift(1))


def compute_features(c: pd.DataFrame, extra: Iterable[FieldScript] = ()) -> pd.DataFrame:
    """`c` has columns open, high, low, close, volume and an ascending date index."""
    close, high, low, volume = c["close"], c["high"], c["low"], c["volume"].astype(float)
    f = pd.DataFrame(index=c.index)

    f["close"] = close
    f["change_pct"] = close.pct_change() * 100
    f["volume"] = volume
    f["turnover_cr_20d"] = (close * volume).rolling(20).mean() / 1e7
    f["vol_ratio_20d"] = volume / volume.shift(1).rolling(20).mean().replace(0, np.nan)

    for n in (20, 50, 200):
        f[f"sma{n}"] = close.rolling(n).mean()
    f["pct_from_sma50"] = (close / f["sma50"] - 1) * 100
    f["pct_from_sma200"] = (close / f["sma200"] - 1) * 100
    f["sma200_slope_20d"] = (f["sma200"] / f["sma200"].shift(20) - 1) * 100
    known = f["sma200"].notna()
    f["sessions_below_sma200"] = _streak(close < f["sma200"]).where(known)
    f["sessions_above_sma200"] = _streak(close >= f["sma200"]).where(known)
    f["sessions_since_golden_cross"] = _since(_crossed_above(f["sma50"], f["sma200"]))

    change = close.diff()
    gain = change.clip(lower=0).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    loss = (-change.clip(upper=0)).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    f["rsi14"] = (100 * gain / (gain + loss).replace(0, np.nan)).where(gain.notna())

    fast = close.ewm(span=12, min_periods=26, adjust=False).mean()
    slow = close.ewm(span=26, min_periods=26, adjust=False).mean()
    f["macd"] = fast - slow
    f["macd_signal"] = f["macd"].ewm(span=9, min_periods=9, adjust=False).mean()
    f["sessions_since_macd_cross"] = _since(_crossed_above(f["macd"], f["macd_signal"]))

    previous = close.shift(1)
    true_range = pd.concat([high - low, (high - previous).abs(), (low - previous).abs()], axis=1).max(axis=1)
    f["atr_pct"] = true_range.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean() / close * 100
    std20 = close.rolling(20).std(ddof=0)
    f["bb_width"] = 4 * std20 / f["sma20"] * 100
    f["bb_width_rank_126d"] = f["bb_width"].rolling(126).rank(pct=True) * 100
    f["zscore_20d"] = (close - f["sma20"]) / std20.replace(0, np.nan)
    f["donchian_high_20d"] = high.shift(1).rolling(20).max()

    f["high_52w"] = high.rolling(252).max()
    f["low_52w"] = low.rolling(252).min()
    f["pct_from_52w_high"] = (close / f["high_52w"] - 1) * 100
    f["pct_from_52w_low"] = (close / f["low_52w"] - 1) * 100
    f["ath"] = high.cummax()
    f["pct_from_ath"] = (close / f["ath"] - 1) * 100
    f["sessions_since_ath"] = _since(high >= f["ath"])

    for n in (5, 21, 63, 252):
        f[f"ret_{n}d"] = (close / close.shift(n) - 1) * 100
    f["mom_12_1"] = (close.shift(21) / close.shift(252) - 1) * 100
    f["volatility_63d"] = close.pct_change().rolling(63).std() * np.sqrt(252) * 100
    f["history_sessions"] = np.arange(1, len(c) + 1, dtype=float)
    f = f[list(FIELDS)]
    for script in extra:
        f[script.name] = script.compute(c.copy()).astype(float)  # a copy: a script cannot alter the candles
    return f.replace([np.inf, -np.inf], np.nan)


def snapshot_rows(f: pd.DataFrame, *, daily: int = 5, weekly_years: int = 5) -> pd.DataFrame:
    """Rows worth storing: the last few sessions, plus the last session of every week for backtests."""
    recent = f.iloc[-daily:]
    cutoff = f.index[-1] - pd.DateOffset(years=weekly_years)
    old = f[f.index > cutoff]
    week = old.index.to_period("W")
    weekly = old[~week.duplicated(keep="last")]
    out = pd.concat([weekly, recent])
    return out[~out.index.duplicated()].sort_index()
```


**No look-ahead.** The value for a day may use only candles up to that day. If a later price slipped in, every backtest would look brilliant and be worthless. The test `test_no_look_ahead` protects this.

**All-time high** means the highest price in the stored history. The first sync loads everything that Kite has, which for older stocks goes back many years.

### Add a field

A new field is a plug-in. Create one file in `plugins/fields/`:

**`plugins/fields/up_days_ratio_20d.py`**

```python
import pandas as pd

from scout_sdk import field


@field("up_days_ratio_20d", "Share of the last 20 sessions that closed higher than the day before, 0 to 1")
def compute(c: pd.DataFrame) -> pd.Series:
    return (c["close"].diff() > 0).where(c["close"].diff().notna()).astype(float).rolling(20).mean()
```


It is loaded within about ten seconds. Then fill in its values for all stocks, which took 31 seconds for 500 stocks:

```bash
scripts/sync.sh --rebuild
```

Do the same after you change the formula of a field. The field appears in the web page, in your criteria and in the planner's list by itself. The gate rejects a field that looks into the future.

## 2. The SQL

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


**Splits and bonuses.** After a corporate action, Kite recalculates the whole past of a stock. Adding new candles to the old series would join two price scales, and a 1:1 bonus would look like a 50% crash. The collector therefore sends the last ten days again each time. If a stored close differs by more than 0.5%, the service refuses the update and asks for the full history.

**Which rows are kept.** The last five sessions, plus one row per week for five years. This is enough for screens and monthly backtests, at a small part of the space.

## 3. The API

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


## Checkpoint

**`tests/samples.py`**

```python
"""Invented prices for tests. Needs nothing but the kit."""

from datetime import date

import numpy as np
import pandas as pd

from scout_sdk.fields import compute_features
from scout_sdk.sample import candle_frame, demo_universe

END = date(2026, 12, 18)


def candles(close, *, volume=1_000_000.0, spread=0.0) -> pd.DataFrame:
    close = np.asarray(close, dtype=float)
    index = pd.bdate_range(end=END, periods=len(close))
    return pd.DataFrame(
        {
            "open": close,
            "high": close * (1 + spread),
            "low": close * (1 - spread),
            "close": close,
            "volume": volume,
        },
        index=index,
    )


def demo_frames(count=60, sessions=900) -> dict[str, pd.DataFrame]:
    return {s: compute_features(candle_frame(rows)) for s, _, _, rows in demo_universe(END, count, sessions)}
```


**`tests/unit/test_features.py`**

```python
import numpy as np
import pandas as pd
import pytest

from scout_sdk.fields import FIELDS, compute_features, snapshot_rows
from tests.samples import candles, demo_frames


def last(close, **kw) -> pd.Series:
    return compute_features(candles(close, **kw)).iloc[-1]


def test_simple_values_by_hand():
    f = last(range(1, 301))
    assert f["sma20"] == pytest.approx(np.mean(range(281, 301)))
    assert f["sma200"] == pytest.approx(np.mean(range(101, 301)))
    assert f["ath"] == 300 and f["pct_from_ath"] == 0 and f["sessions_since_ath"] == 0
    assert f["rsi14"] == pytest.approx(100)  # it only ever rose
    assert f["ret_5d"] == pytest.approx((300 / 295 - 1) * 100)
    assert f["mom_12_1"] == pytest.approx((279 / 48 - 1) * 100)
    assert f["turnover_cr_20d"] == pytest.approx(np.mean(range(281, 301)) * 1_000_000 / 1e7)


def test_sessions_below_sma200_counts_the_current_streak_only():
    f = compute_features(candles([100] * 250 + [90] * 3 + [130] + [80] * 7))
    assert f["sessions_below_sma200"].iloc[-1] == 7
    assert f["sessions_above_sma200"].iloc[-8] == 1


def test_golden_cross_is_dated_correctly():
    f = compute_features(candles([100] * 210 + [90] * 60 + [140] * 60))
    crossed = (f["sma50"] > f["sma200"]) & (f["sma50"].shift(1) <= f["sma200"].shift(1))
    day = np.flatnonzero(crossed.to_numpy())[-1]
    assert f["sessions_since_golden_cross"].iloc[-1] == len(f) - 1 - day


def test_rsi_matches_a_direct_wilder_loop():
    close = np.random.default_rng(1).normal(0, 1, 200).cumsum() + 500
    d = np.diff(close)
    gain, loss = max(d[0], 0), max(-d[0], 0)
    for x in d[1:]:
        gain, loss = (gain * 13 + max(x, 0)) / 14, (loss * 13 + max(-x, 0)) / 14
    assert last(close)["rsi14"] == pytest.approx(100 - 100 / (1 + gain / loss))


@pytest.mark.parametrize("cut", [260, 400, 777])
def test_no_look_ahead(cut):
    """Features of day t must not change when later candles arrive. This test guards every backtest."""
    close = 100 * np.exp(np.random.default_rng(7).normal(0, 0.02, 900).cumsum())
    data = candles(close, spread=0.01)
    whole, prefix = compute_features(data), compute_features(data.iloc[:cut])
    pd.testing.assert_series_equal(whole.iloc[cut - 1], prefix.iloc[-1])


def test_short_history_gives_nan_not_numbers():
    f = last(range(1, 101))
    assert np.isnan(f["sma200"]) and np.isnan(f["sessions_below_sma200"]) and np.isnan(f["high_52w"])


def test_flat_price_and_zero_volume_do_not_produce_infinity():
    f = compute_features(candles([100] * 300, volume=0))
    assert not np.isinf(f.to_numpy()).any()


def test_a_close_below_sma200_is_always_below_the_all_time_high():
    """Why strategy 1 asks for a distance from the high: 'below the high' alone would add nothing."""
    for f in demo_frames(20).values():
        below = f[f["sessions_below_sma200"] > 0]
        assert (below["pct_from_ath"] < 0).all()


def test_snapshots_keep_recent_days_and_week_ends():
    rows = snapshot_rows(compute_features(candles(range(1, 1001))))
    assert list(rows.columns) == list(FIELDS)
    assert rows.index.is_unique and rows.index.is_monotonic_increasing
    assert len(rows) == pytest.approx(1000 / 5 + 5, abs=2)
```


**`tests/integration/conftest.py`**

```python
import os
import subprocess
import sys

import psycopg
import pytest

HOST = os.environ.get("TEST_DB", "localhost:55432")
DB = f"{HOST}/scout_test"  # its own database, so that a test never deletes what scripts/alone.py loaded
ADMIN = f"postgresql://postgres:test@{DB}"
SERVICES = ("marketdata", "screener", "agents", "gateway", "orders")


@pytest.fixture(scope="session", autouse=True)
def migrated():
    with psycopg.connect(f"postgresql://postgres:test@{HOST}/scout", autocommit=True) as c:
        if not c.execute("select 1 from pg_database where datname = 'scout_test'").fetchone():
            c.execute("create database scout_test")
    with psycopg.connect(ADMIN, autocommit=True) as c:
        for s in SERVICES:
            c.execute(f"drop schema if exists {s} cascade")
        c.execute("drop table if exists schema_migrations")
    env = os.environ | {"ADMIN_DATABASE_URL": ADMIN} | {f"{r.upper()}_DB_PASSWORD": "pw" for r in SERVICES}
    for _ in range(2):  # the second run must change nothing
        subprocess.run([sys.executable, "-m", "scout.common.migrate"], env=env, check=True)


@pytest.fixture(scope="session")
def url():
    return lambda role: f"postgresql://{role}:pw@{DB}"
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


**`docker-compose.test.yml`**

```yaml
# A throwaway Postgres and Redis, for the integration tests and for scripts/alone.py:
#   docker compose -f docker-compose.test.yml up -d --wait
name: stock-scout-test
services:
  postgres:
    image: postgres:17-alpine
    environment: { POSTGRES_DB: scout, POSTGRES_PASSWORD: test }
    ports: ["127.0.0.1:55432:5432"]
    tmpfs: [/var/lib/postgresql/data]
    healthcheck:
      test: [CMD-SHELL, "pg_isready -h 127.0.0.1 -U postgres -d scout"]
      interval: 1s
      retries: 60
  redis:
    image: redis:8-alpine
    command: [redis-server, --protected-mode, "no", --save, ""]
    ports: ["127.0.0.1:56379:6379"]
    healthcheck:
      test: [CMD, redis-cli, ping]
      interval: 1s
      retries: 60
```


```bash
.venv/bin/python -m pytest -q tests/unit/test_features.py

docker compose -f docker-compose.test.yml up -d --wait
.venv/bin/python -m pytest -q -m integration
docker compose -f docker-compose.test.yml down
```

`scripts/alone.py` starts any service by itself on this throwaway database:

**`scripts/alone.py`**

```python
"""Starts ONE service by itself, on a throwaway database with invented prices, so that you can try it
before the rest exists. For learning only: the running system uses docker-compose.yml.

  docker compose -f docker-compose.test.yml up -d --wait     throwaway Postgres and Redis
  .venv/bin/python scripts/alone.py db                       create the tables
  .venv/bin/python scripts/alone.py marketdata               start a service (Ctrl+C stops it); also
                                                             screener, agents, worker, orders, gateway
  .venv/bin/python scripts/alone.py load                     send 60 invented stocks to market data
  .venv/bin/python scripts/alone.py sync                     real prices instead, after `kite auth login`; also
                                                             download, import and live. They need the
                                                             gateway, and take the options of scripts/*.sh
  .venv/bin/python scripts/alone.py call screener POST /v1/screens '{"strategy_id": "golden_cross"}'
"""

import json
import os
import secrets
import subprocess
import sys
from datetime import date

import httpx

PROGRAMS = {"sync": "sync", "download": "downloads", "import": "imports", "live": "live"}  # from step 12 on
PORTS = {"marketdata": 8001, "screener": 8002, "agents": 8003, "orders": 8004, "gateway": 8005}
TOKEN = "only-for-trying-one-service-alone"  # noqa: S105 - protects invented data on this computer
DB = "localhost:55432/scout"


def environment(role: str) -> dict[str, str]:
    urls = {f"{name.upper()}_URL": f"http://127.0.0.1:{port}" for name, port in PORTS.items()}
    return {
        **os.environ, **urls, "INTERNAL_TOKEN": TOKEN, "DATABASE_URL": f"postgresql://{role}:pw@{DB}",
        "REDIS_URL": "redis://localhost:56379/0", "LLM_PROVIDER": "stub",
    }  # fmt: skip


def run(argv: list[str], env: dict[str, str]) -> int:
    try:
        return subprocess.run([sys.executable, "-m", *argv], env=env, check=False).returncode  # noqa: S603
    except KeyboardInterrupt:
        return 0


def load() -> None:
    from scout_sdk.sample import demo_classes, demo_holdings, demo_minutes, demo_trades, demo_universe

    stocks = demo_universe(date.today(), 60)
    url = f"http://127.0.0.1:{PORTS['marketdata']}/v1"
    with httpx.Client(headers={"x-internal-token": TOKEN}, timeout=60, trust_env=False) as c:
        listed = [{"symbol": s, "name": n, "instrument_token": t} for s, n, t, _ in stocks]
        c.put(f"{url}/instruments", json=listed).raise_for_status()
        c.put(f"{url}/classes", json=demo_classes(stocks)).raise_for_status()
        for s, _, _, rows in stocks:
            body = {"symbol": s, "mode": "replace", "candles": rows}
            c.put(f"{url}/candles", json=body).raise_for_status()
            days = {"symbol": s, "first": rows[-5][0], "last": rows[-1][0], "bars": demo_minutes(rows)}
            c.put(f"{url}/minutes", json=days).raise_for_status()
        c.put(f"{url}/holdings", json=demo_holdings(stocks)).raise_for_status()
        c.put(f"{url}/trades", json=demo_trades(stocks)).raise_for_status()
    print(f"loaded {len(stocks)} invented stocks")


def call(service: str, method: str, path: str, body: str = "") -> int:
    headers = {"x-internal-token": TOKEN}
    try:
        r = httpx.request(method, f"http://127.0.0.1:{PORTS[service]}{path}", headers=headers, timeout=130,
                          json=json.loads(body) if body else None, trust_env=False)  # fmt: skip
    except httpx.ConnectError:
        print(f"{service} does not run. Start it in another terminal: scripts/alone.py {service}")
        return 1
    print(f"HTTP {r.status_code}")
    print(json.dumps(r.json(), indent=2, ensure_ascii=False))
    return 0


def main(args: list[str]) -> int:
    match args:
        case ["db"]:
            passwords = {
                f"{r}_DB_PASSWORD": "pw" for r in ("MARKETDATA", "SCREENER", "AGENTS", "GATEWAY", "ORDERS")
            }
            admin = {"ADMIN_DATABASE_URL": f"postgresql://postgres:test@{DB}"}
            return run(["scout.common.migrate"], os.environ | admin | passwords)
        case ["load"]:
            load()
        case ["call", service, method, path, *body] if service in PORTS and len(body) < 2:
            return call(service, method, path, *body)
        case [program, *options] if program in PROGRAMS:
            env = os.environ | {"SCOUT_URL": f"http://127.0.0.1:{PORTS['gateway']}", "INGEST_KEY": TOKEN}
            env.setdefault("STOCKS", "list")  # the throwaway database lies in memory
            return run([f"scout.collector.{PROGRAMS[program]}", *options], env)
        case ["worker"]:
            return run(["scout.agents.worker"], environment("agents"))
        case [service] if service in PORTS:
            env = environment(service)
            if service == "gateway":
                import psycopg

                from scout.gateway.security import hash_password

                with psycopg.connect(env["DATABASE_URL"]) as c:  # each start makes a new first user
                    c.execute("delete from users")
                password = secrets.token_urlsafe(9)
                print(
                    f"sign in at http://127.0.0.1:{PORTS[service]} as admin, password {password}", flush=True
                )
                env["SCOUT_PASSWORD_HASH"] = hash_password(password)
                env |= {
                    k: secrets.token_urlsafe(32) for k in ("SESSION_SECRET", "DESK_KEY", "BRIDGE_KEY")
                } | {"INGEST_KEY": TOKEN}
            port = str(PORTS[service])
            return run(["uvicorn", f"scout.{service}.app:app", "--port", port, "--no-access-log"], env)
        case _:
            print(__doc__)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
```

