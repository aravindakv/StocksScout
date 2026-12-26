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

from scout.common.contracts import CandleBatch, Holding, Instrument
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


async def sync_state(pool: Pool) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            """select i.symbol, i.name, i.instrument_token, max(c.date) as last_date, count(c.date) as candles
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
            """select distinct on (f.symbol) f.symbol, i.name, i.tick_size, f.date, f.data
               from features f join instruments i using (symbol)
               where i.active and f.date <= %s and f.date > %s order by f.symbol, f.date desc""",
            (as_of, as_of - timedelta(days=10)),
        )
        rows = [
            {"symbol": r["symbol"], "name": r["name"], "tick_size": r["tick_size"], **r["data"]}
            for r in await cur.fetchall()
        ]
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
    HeadlineLabel,
    Holding,
    Instrument,
    NewsItem,
    Quote,
    Symbol,
)
from scout.common.db import make_pool, ping
from scout.common.plugins import PluginHost, watch
from scout.common.service import create_app, require_internal
from scout.marketdata import repository as repo
from scout.marketdata import today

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


@api.get("/sync-state")
async def get_sync_state() -> list[dict[str, Any]]:
    return await repo.sync_state(pool)


@api.put("/candles")
async def put_candles(batch: CandleBatch) -> dict[str, Any]:
    try:
        return await repo.ingest(pool, batch, plugins.current.scripts)
    except ForeignKeyViolation:
        raise HTTPException(404, f"{batch.symbol} is not in the universe") from None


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


# ---------- live prices, company accounts, news ----------
@api.put("/quotes")
async def put_quotes(items: list[Quote]) -> dict[str, int]:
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


**`tests/integration/test_marketdata.py`**

```python
"""SQL and access rights against a real Postgres."""

from datetime import date, timedelta

import psycopg
import pytest

from scout.common.contracts import CandleBatch, Holding, Instrument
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
            await c.execute("truncate candles, features")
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
```


**`tests/integration/test_today.py`**

```python
"""Live prices, company accounts and headlines against a real Postgres."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from scout.common.contracts import Accounts, HeadlineLabel, Instrument, NewsItem, Quote
from scout.common.db import make_pool
from scout.marketdata import repository as repo
from scout.marketdata import today

pytestmark = pytest.mark.integration
NOW = datetime.now(UTC)


@pytest.fixture
async def pool(url):
    async with make_pool(url("marketdata")) as p:
        await repo.upsert_instruments(
            p, [Instrument(symbol=s, instrument_token=i) for i, s in enumerate("AB")]
        )
        async with p.connection() as c:
            await c.execute("truncate quotes, accounts, news")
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
```


## Test this step

```bash test
docker compose -f docker-compose.test.yml up -d --wait
.venv/bin/python -m pytest -q -m integration tests/integration/test_marketdata.py tests/integration/test_today.py
```

Expected: `18 passed`.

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
