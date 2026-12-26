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
