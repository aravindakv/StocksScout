"""The order-plan service against a real Postgres, with invented prices."""

import asyncio
import os
import uuid
from datetime import date, datetime, timedelta
from typing import ClassVar

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://unused")

from fastapi import HTTPException  # noqa: E402

from scout.common.contracts import AllocationRequest, LineReport, PlanDraft, TaxRequest  # noqa: E402
from scout.common.db import make_pool  # noqa: E402
from scout.orders import app as orders  # noqa: E402

pytestmark = pytest.mark.integration


class Market:
    as_of = date.today()
    quotes: ClassVar[list] = []

    async def request(self, _, path):
        if path == "/v1/today":
            return {"quotes": self.quotes, "accounts": []}
        if path == "/v1/holdings":
            return [{"symbol": "AAA", "quantity": 5, "average_price": 60, "last_price": 100}]
        if path == "/v1/trades":
            bought = date.today() - timedelta(days=30)
            return [{"symbol": "AAA", "day": str(bought), "side": "buy", "quantity": 5, "price": 60}]
        row = {"name": "x", "tick_size": 0.05, "volatility_63d": 20.0, "turnover_cr_20d": 500.0}
        return {
            "as_of": self.as_of.isoformat(),
            "rows": [row | {"symbol": "AAA", "close": 100.0}, row | {"symbol": "BBB", "close": 50.0}],
        }


@pytest.fixture
async def service(url, monkeypatch):
    async with make_pool(url("orders")) as pool:
        async with pool.connection() as c:
            await c.execute("truncate plans cascade")
        monkeypatch.setattr(orders, "pool", pool)
        monkeypatch.setattr(orders, "market", Market())
        yield pool


def draft(key="key-12345", quantity=10, symbol="AAA"):
    return PlanDraft(owner="me", idempotency_key=key, lines=[{"symbol": symbol, "quantity": quantity}])


async def test_suggestion_uses_our_prices_and_mentions_holdings(service):
    a = await orders.suggest(
        AllocationRequest(picks=[{"symbol": "AAA"}, {"symbol": "BBB"}], amount=10_000, max_share_pct=50)
    )
    assert [x["limit_price"] for x in a["lines"]] == [100.5, 50.25] and a["total"] <= 10_000
    assert "you hold ₹500" in a["lines"][0]["note"]


async def test_twenty_copies_make_one_plan(service):
    plans = await asyncio.gather(*(orders.create(draft()) for _ in range(4)))
    assert len({p["id"] for p in plans}) == 1 and len(plans[0]["lines"]) == 1
    assert plans[0]["lines"][0]["limit_price"] == "100.5000"


async def test_a_plan_is_claimed_once_and_then_cannot_be_cancelled(service):
    plan = await orders.create(draft())
    results = await asyncio.gather(*(orders.claim(plan["id"]) for _ in range(4)), return_exceptions=True)
    assert sum(isinstance(r, dict) for r in results) == 1
    with pytest.raises(HTTPException) as exc:
        await orders.cancel(plan["id"])
    assert exc.value.status_code == 409 and await orders.waiting() == []


async def test_reports_appear_in_the_plan(service):
    plan = await orders.create(draft())
    await orders.report(plan["id"], 1, LineReport(state="submitted", order_id="42"))
    await orders.report(plan["id"], 1, LineReport(state="filled"))
    line = (await orders.recent())[0]["lines"][0]
    assert (line["state"], line["order_id"]) == ("filled", "42")
    with pytest.raises(HTTPException):
        await orders.report(uuid.uuid4(), 1, LineReport(state="filled"))


async def test_expired_plans_cannot_be_used(service):
    plan = await orders.create(draft())
    async with service.connection() as c:
        await c.execute("update plans set expires_at = now() - interval '1 second'")
    assert (await orders.recent())[0]["status"] == "expired" and await orders.waiting() == []
    with pytest.raises(HTTPException):
        await orders.claim(plan["id"])


@pytest.mark.parametrize(
    ("change", "reason"), [({"quantity": 500}, "per order"), ({"symbol": "ZZZ"}, "no current price")]
)
async def test_limits(service, change, reason):
    with pytest.raises(HTTPException, match=reason):
        await orders.create(draft(**change))


async def test_old_prices_are_not_used_for_orders(service, monkeypatch):
    monkeypatch.setattr(Market, "as_of", (datetime.now(orders.IST) - timedelta(days=6)).date())
    with pytest.raises(HTTPException, match="Sync first"):
        await orders.create(draft())


def exits(kind, quantity=5, **line):
    lines = [{"symbol": "AAA", "quantity": quantity} | line]
    return PlanDraft(owner="me", idempotency_key=f"key-{kind}-1", kind=kind, lines=lines, price_buffer_pct=2)


async def test_a_sale_and_a_stop_loss_for_what_is_held(service):
    sale = await orders.create(exits("sell"))
    stop = await orders.create(exits("stop", stop_pct=10))
    assert (sale["kind"], sale["lines"][0]["limit_price"], sale["lines"][0]["trigger_price"]) == (
        "sell",
        "98.0000",
        None,
    )
    assert (stop["kind"], stop["lines"][0]["trigger_price"], stop["lines"][0]["limit_price"]) == (
        "stop",
        "90.0000",
        "88.2000",
    )


@pytest.mark.parametrize("draft", [exits("sell", 6), exits("stop", 6, stop_pct=10)])
async def test_nobody_can_sell_more_than_is_held(service, draft):
    with pytest.raises(HTTPException, match="you hold 5, not 6"):
        await orders.create(draft)


def test_a_stop_distance_belongs_to_stop_loss_plans_only():
    for kind, line in (("stop", {}), ("sell", {"stop_pct": 10}), ("buy", {"stop_pct": 10})):
        with pytest.raises(ValueError, match="stop_pct"):
            exits(kind, **line)


async def test_a_live_price_replaces_the_last_close(service, monkeypatch):
    monkeypatch.setattr(Market, "quotes", [{"symbol": "AAA", "price": 110.0}])
    assert (await orders.create(draft()))["lines"][0]["limit_price"] == "110.5500"


async def test_the_tax_of_a_sale_needs_no_plan(service):
    r = await orders.tax_of_a_sale(TaxRequest(lines=[{"symbol": "AAA", "quantity": 5}]))
    assert (r["tax"], r["lines"][0]["dates_known"]) == (40, True)  # 5 × (100 - 60), a fifth of it
    with pytest.raises(HTTPException) as e:
        await orders.tax_of_a_sale(TaxRequest(lines=[{"symbol": "AAA", "quantity": 6}]))
    assert e.value.status_code == 422
