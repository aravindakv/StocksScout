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
