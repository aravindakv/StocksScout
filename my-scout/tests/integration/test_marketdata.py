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
