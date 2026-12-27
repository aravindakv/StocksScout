# Step 11: Allocations and order plans

**Goal:** divide an amount over stocks, and store plans to buy, sell or set stop-losses. This service cannot order anything: it has no connection to Kite.

**More about it:** `docs/16-orders.md`, section 2

## Create

**`scout/orders/allocation.py`**

```python
"""Splits an amount of money over a list of stocks. Arithmetic, not advice: it does not know which
stock is better, only how to divide the money by a rule that you choose.

  equal   the same amount for each stock
  calm    more for stocks that swing less, so that each contributes about the same movement
  fit     more for stocks with a higher fit from a combination of strategies
"""

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

MAX_SHARE_OF_TURNOVER = 0.01  # an order above 1% of a day's trading would move the price


@dataclass(frozen=True)
class Candidate:
    symbol: str
    name: str
    close: float
    tick_size: float
    volatility: float | None  # annualised, %
    turnover_cr: float
    fit: float | None = None
    held_value: float = 0.0


@dataclass
class Line:
    symbol: str
    name: str
    last_close: float
    limit_price: float
    quantity: int
    value: float
    share_pct: float
    note: str


def limit_price(close: float, buffer_pct: float, tick: float) -> Decimal:
    """The most you would pay per share: close plus buffer, rounded down to a price the exchange accepts."""
    step = Decimal(str(tick))
    raw = Decimal(str(close)) * (1 + Decimal(str(buffer_pct)) / 100)
    return max(step, (raw / step).to_integral_value(ROUND_FLOOR) * step)


def lowest_price(price: float | Decimal, buffer_pct: float, tick: float) -> Decimal:
    """The least you would accept per share: price minus buffer, rounded up to a valid price."""
    step = Decimal(str(tick))
    raw = Decimal(str(price)) * (1 - Decimal(str(buffer_pct)) / 100)
    return max(step, (raw / step).to_integral_value(ROUND_CEILING) * step)


def stop_prices(price: float, stop_pct: float, buffer_pct: float, tick: float) -> tuple[Decimal, Decimal]:
    """Trigger and limit of a stop-loss. The limit lies below the trigger, so that the sale still
    works when the price falls quickly."""
    step = Decimal(str(tick))
    raw = Decimal(str(price)) * (1 - Decimal(str(stop_pct)) / 100)
    trigger = max(step * 2, (raw / step).to_integral_value(ROUND_FLOOR) * step)
    limit = (trigger * (1 - Decimal(str(buffer_pct)) / 100) / step).to_integral_value(ROUND_FLOOR) * step
    return trigger, max(step, min(limit, trigger - step))


def weights(stocks: list[Candidate], method: str) -> list[float]:
    if method == "equal":
        return [1.0] * len(stocks)
    if method == "calm":
        if any(not s.volatility for s in stocks):
            raise ValueError("volatility is missing for a stock, so 'calm' cannot be used")
        return [1 / s.volatility for s in stocks if s.volatility]
    if any(s.fit is None for s in stocks):
        raise ValueError("'fit' needs the result of a combination of strategies")
    return [max(s.fit or 0.0, 1.0) for s in stocks]


def capped_shares(raw: list[float], cap: float) -> list[float]:
    """Shares that add up to 1 with none above the cap. What a capped stock gives up goes to the
    others in proportion. If all are capped, the rest of the money stays unspent."""
    share, free = [0.0] * len(raw), set(range(len(raw)))
    while free:
        left, total = 1 - sum(share), sum(raw[i] for i in free)
        over = {i for i in free if left * raw[i] / total >= cap - 1e-12}
        if not over:
            for i in free:
                share[i] = left * raw[i] / total
            break
        for i in over:
            share[i] = cap
        free -= over
        if 1 - sum(share) <= 1e-12:
            break
    return share


def allocate(
    stocks: list[Candidate], amount: float, method: str, max_share_pct: float, buffer_pct: float
) -> tuple[list[Line], list[str]]:
    share = capped_shares(weights(stocks, method), min(1.0, max_share_pct / 100))
    price = [float(limit_price(s.close, buffer_pct, s.tick_size)) for s in stocks]
    ceiling = [min(amount * max_share_pct / 100, s.turnover_cr * 1e7 * MAX_SHARE_OF_TURNOVER) for s in stocks]
    target = [min(amount * w, c) for w, c in zip(share, ceiling, strict=True)]
    quantity = [int(t / p + 1e-9) for t, p in zip(target, price, strict=True)]
    # Whole shares leave money over. Spend it one share at a time where the target is missed by most.
    while True:
        spent = sum(q * p for q, p in zip(quantity, price, strict=True))
        room = [
            i for i in range(len(stocks))
            if spent + price[i] <= amount and (quantity[i] + 1) * price[i] <= ceiling[i]
            and quantity[i] * price[i] < target[i]
        ]  # fmt: skip
        if not room:
            break
        quantity[max(room, key=lambda i: (target[i] - quantity[i] * price[i], -i))] += 1
    lines = []
    for i, s in enumerate(stocks):
        notes = []
        if quantity[i] == 0:
            notes.append("one share costs more than this stock's part")
        elif target[i] < amount * share[i] - 1:
            notes.append("limited to 1% of its average daily trading")
        if s.held_value > 0:
            notes.append(f"you hold ₹{s.held_value:,.0f} of it already")
        value = quantity[i] * price[i]
        lines.append(
            Line(s.symbol, s.name, s.close, price[i], quantity[i], round(value, 2), round(value / amount * 100, 1),
                 "; ".join(notes))
        )  # fmt: skip
    remarks = []
    if len(stocks) * max_share_pct < 100:
        remarks.append(
            f"With at most {max_share_pct:g}% per stock, {len(stocks)} stocks can use "
            f"{len(stocks) * max_share_pct:g}% of the amount. The rest stays unspent."
        )
    if len(stocks) < 5:
        remarks.append("With fewer than five stocks, a single bad one weighs heavily.")
    return lines, remarks
```


**`scout/orders/app.py`**

```python
"""Order plans: suggests allocations and keeps plans until the order desk picks them up.

This service cannot reach Kite. It is separate from the screener on purpose: the screener runs
plug-ins, and no plug-in should be able to touch a plan.
"""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, FastAPI, HTTPException

from scout.common.config import CommonSettings
from scout.common.contracts import AllocationRequest, LineReport, PlanDraft
from scout.common.db import make_pool, ping
from scout.common.resilience import ResilientClient
from scout.common.service import create_app, require_internal
from scout.orders.allocation import Candidate, allocate, limit_price, lowest_price, stop_prices


class OrderSettings(CommonSettings):
    max_order_inr: Decimal = Decimal(50_000)
    max_plan_inr: Decimal = Decimal(200_000)
    plan_hours: int = 16  # from the evening until after the next morning's opening
    max_price_age_days: int = 4
    keep_plans_days: int = 365


settings = OrderSettings()  # type: ignore[call-arg]
pool = make_pool(settings.database_url, max_size=4)
market = ResilientClient("marketdata", settings.marketdata_url, settings.internal_token, timeout=20)
IST = ZoneInfo("Asia/Kolkata")


async def forget_old_plans() -> None:
    while True:
        with contextlib.suppress(Exception):
            async with pool.connection() as conn:
                await conn.execute(
                    "delete from plans where created_at < now() - make_interval(days => %s)",
                    (settings.keep_plans_days,),
                )
        await asyncio.sleep(86_400)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await pool.open()
    task = asyncio.create_task(forget_old_plans())
    yield
    task.cancel()
    await market.aclose()
    await pool.close()


app = create_app("orders", lifespan=lifespan, ready=lambda: ping(pool), log_level=settings.log_level)
api = APIRouter(prefix="/v1", dependencies=[Depends(require_internal(settings.internal_token))])


async def prices(symbols: list[str]) -> tuple[date, dict[str, dict[str, Any]]]:
    """Today's figures from our own data. What the browser believes about prices is never used."""
    body = await market.request("GET", "/v1/features")
    if body["as_of"] is None:
        raise HTTPException(409, "no market data yet")
    as_of = date.fromisoformat(body["as_of"])
    if (datetime.now(IST).date() - as_of).days > settings.max_price_age_days:
        raise HTTPException(
            409, f"the prices are from {as_of}. Sync first: orders must not be based on old prices"
        )
    rows = {r["symbol"]: r for r in body["rows"]}
    for q in (await market.request("GET", "/v1/today"))["quotes"]:  # during market hours, a fresher price
        if q["symbol"] in rows:
            rows[q["symbol"]] = rows[q["symbol"]] | {"close": q["price"]}
    if missing := [s for s in symbols if s not in rows]:
        raise HTTPException(422, f"no current price for {', '.join(missing)}")
    return as_of, rows


@api.post("/allocations")
async def suggest(req: AllocationRequest) -> dict[str, Any]:
    """A suggestion only. Nothing is stored."""
    as_of, rows = await prices([p.symbol for p in req.picks])
    held = {h["symbol"]: h["quantity"] * h["last_price"] for h in await market.request("GET", "/v1/holdings")}
    stocks = [
        Candidate(
            p.symbol, rows[p.symbol]["name"], rows[p.symbol]["close"], rows[p.symbol]["tick_size"],
            rows[p.symbol].get("volatility_63d"), rows[p.symbol].get("turnover_cr_20d") or 0.0, p.fit,
            held.get(p.symbol, 0.0),
        )
        for p in {p.symbol: p for p in req.picks}.values()
    ]  # fmt: skip
    try:
        lines, notes = allocate(stocks, req.amount, req.method, req.max_share_pct, req.price_buffer_pct)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    total = round(sum(x.value for x in lines), 2)
    return {
        "as_of": as_of, "method": req.method, "amount": req.amount, "total": total, "left": round(req.amount - total, 2),
        "lines": [asdict(x) for x in lines], "notes": notes,
        "limits": {"order": settings.max_order_inr, "plan": settings.max_plan_inr},
    }  # fmt: skip


async def buy_lines(
    draft: PlanDraft, rows: dict[str, dict[str, Any]]
) -> list[tuple[Decimal, Decimal | None]]:
    prices: list[tuple[Decimal, Decimal | None]] = []
    total = Decimal(0)
    for x in draft.lines:
        r = rows[x.symbol]
        price = limit_price(r["close"], draft.price_buffer_pct, r["tick_size"])
        value = price * x.quantity
        if value > settings.max_order_inr:
            raise HTTPException(
                422, f"{x.symbol}: ₹{value:,.0f} is above the limit of ₹{settings.max_order_inr:,} per order"
            )
        total += value
        prices.append((price, None))
    if total > settings.max_plan_inr:
        raise HTTPException(422, f"₹{total:,.0f} is above the limit of ₹{settings.max_plan_inr:,} per plan")
    return prices


async def exit_lines(
    draft: PlanDraft, rows: dict[str, dict[str, Any]]
) -> list[tuple[Decimal, Decimal | None]]:
    """Sales and stop-losses are only possible for what you hold. The desk checks it again with Kite."""
    held = {h["symbol"]: h["quantity"] for h in await market.request("GET", "/v1/holdings")}
    prices: list[tuple[Decimal, Decimal | None]] = []
    for x in draft.lines:
        if x.quantity > held.get(x.symbol, 0):
            raise HTTPException(422, f"{x.symbol}: you hold {held.get(x.symbol, 0):g}, not {x.quantity}")
        r = rows[x.symbol]
        if draft.kind == "sell":
            prices.append((lowest_price(r["close"], draft.price_buffer_pct, r["tick_size"]), None))
        else:
            trigger, limit = stop_prices(r["close"], x.stop_pct or 0, draft.price_buffer_pct, r["tick_size"])
            prices.append((limit, trigger))
    return prices


@api.post("/plans", status_code=201)
async def create(draft: PlanDraft) -> dict[str, Any]:
    as_of, rows = await prices([x.symbol for x in draft.lines])
    priced = await (buy_lines if draft.kind == "buy" else exit_lines)(draft, rows)
    stored = []
    for n, (x, (limit, trigger)) in enumerate(zip(draft.lines, priced, strict=True), 1):
        r = rows[x.symbol]
        stored.append((n, x.symbol, r["name"], x.quantity, r["close"], limit, r["tick_size"], trigger))
    plan_id = uuid.uuid4()
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            """insert into plans (id, owner, idempotency_key, kind, as_of, expires_at)
               values (%s, %s, %s, %s, %s, now() + %s) on conflict (owner, idempotency_key) do nothing returning id""",
            (
                plan_id,
                draft.owner,
                draft.idempotency_key,
                draft.kind,
                as_of,
                timedelta(hours=settings.plan_hours),
            ),
        )
        if await cur.fetchone() is None:  # the same click arrived twice
            await cur.execute(
                "select id from plans where owner = %s and idempotency_key = %s",
                (draft.owner, draft.idempotency_key),
            )
            first = await cur.fetchone()
            assert first
            plan_id = first["id"]
        else:
            await cur.executemany(
                """insert into lines (plan_id, line, symbol, name, quantity, last_close, limit_price, tick_size,
                                         trigger_price)
                   values (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                [(plan_id, *s) for s in stored],
            )
    return (await read(plan_id=plan_id))[0]


async def read(
    *, plan_id: uuid.UUID | None = None, only_open: bool = False, limit: int = 20
) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            """select p.id, p.owner, p.kind, p.as_of, p.created_at, p.expires_at,
                      case when p.status = 'waiting' and p.expires_at < now() then 'expired' else p.status end as status,
                      (select sum(quantity * limit_price) from lines where plan_id = p.id)::float as total,
                      (select json_agg(json_build_object('line', line, 'symbol', symbol, 'name', name,
                          'quantity', quantity, 'last_close', last_close::text, 'limit_price', limit_price::text,
                          'trigger_price', trigger_price::text,
                          'tick_size', tick_size::text, 'state', state, 'order_id', order_id, 'message', message)
                          order by line) from lines where plan_id = p.id) as lines
               from plans p
               where (%(id)s::uuid is null or p.id = %(id)s)
                 and (not %(open)s or (p.status = 'waiting' and p.expires_at > now()))
               order by p.created_at desc limit %(limit)s""",
            {"id": plan_id, "open": only_open, "limit": limit},
        )
        return await cur.fetchall()


@api.get("/plans")
async def recent() -> list[dict[str, Any]]:
    return await read()


async def change(plan_id: uuid.UUID, status: str) -> dict[str, str]:
    """Only a waiting plan can change, and only once: whoever comes second is told so."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """update plans set status = %s, claimed_at = case when %s = 'claimed' then now() end
               where id = %s and status = 'waiting' and expires_at > now()""",
            (status, status, plan_id),
        )
    if cur.rowcount == 0:
        raise HTTPException(409, "this plan is not waiting any more: it was used, cancelled or has expired")
    return {"status": status}


@api.post("/plans/{plan_id}/cancel")
async def cancel(plan_id: uuid.UUID) -> dict[str, str]:
    return await change(plan_id, "cancelled")


# ---------- for the order desk ----------
@api.get("/desk/plans")
async def waiting() -> list[dict[str, Any]]:
    return await read(only_open=True)


@api.post("/desk/plans/{plan_id}/claim")
async def claim(plan_id: uuid.UUID) -> dict[str, str]:
    """Reserves the plan for one desk, before the first order. Two desks can never both place it."""
    return await change(plan_id, "claimed")


@api.put("/desk/plans/{plan_id}/lines/{line}")
async def report(plan_id: uuid.UUID, line: int, r: LineReport) -> dict[str, str]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            """update lines set state = %s, order_id = coalesce(%s, order_id), message = %s, updated_at = now()
               where plan_id = %s and line = %s""",
            (r.state, r.order_id, r.message, plan_id, line),
        )
    if cur.rowcount == 0:
        raise HTTPException(404, "no such line")
    return {"state": r.state}


app.include_router(api)
```


**`tests/unit/test_allocation.py`**

```python
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from scout.orders.allocation import (
    Candidate,
    allocate,
    capped_shares,
    limit_price,
    lowest_price,
    stop_prices,
)


def stock(symbol="A", close=100.0, vol=20.0, turnover=1000.0, fit=None, held=0.0, tick=0.05):
    return Candidate(symbol, symbol, close, tick, vol, turnover, fit, held)


def shares(stocks, amount=100_000, method="equal", cap=100, buffer=0.0):
    lines, _ = allocate(stocks, amount, method, cap, buffer)
    return [x.quantity for x in lines]


def test_equal_split_by_hand():
    assert shares([stock("A", 100), stock("B", 250)], 1000) == [5, 2]


def test_calm_gives_more_to_the_calmer_stock():
    """Volatility 10 and 30: weights 1/10 and 1/30, so three quarters and one quarter."""
    assert shares([stock("A", 10, vol=10), stock("B", 10, vol=30)], 10_000, "calm") == [750, 250]


def test_fit_is_proportional():
    assert shares([stock("A", 10, fit=80), stock("B", 10, fit=20)], 10_000, "fit") == [800, 200]


def test_cap_redistributes_and_leaves_the_rest_unspent():
    assert capped_shares([8, 1, 1], 0.5) == pytest.approx([0.5, 0.25, 0.25])
    lines, notes = allocate([stock("A"), stock("B")], 100_000, "equal", 25, 0)
    assert [x.share_pct for x in lines] == [25, 25] and "stays unspent" in notes[0]


def test_leftover_money_buys_single_shares_where_most_is_missing():
    assert shares([stock("A", 300), stock("B", 300), stock("C", 300)], 1000) == [1, 1, 1]
    assert shares([stock("A", 60), stock("B", 60)], 180) == [2, 1]  # 90 each: one share each, then one more


def test_unaffordable_and_thinly_traded_stocks_are_explained():
    lines, _ = allocate(
        [stock("A", 90_000), stock("B", 10, turnover=0.1), stock("C", held=5000)], 30_000, "equal", 100, 0
    )
    assert lines[0].quantity == 0 and "costs more" in lines[0].note
    assert lines[1].value == 10_000 and lines[1].value <= 0.1e7 * 0.01 + 1e-6
    assert "you hold ₹5,000" in lines[2].note


def test_missing_figures_are_refused_not_guessed():
    with pytest.raises(ValueError, match="volatility"):
        shares([stock(vol=None)], method="calm")
    with pytest.raises(ValueError, match="combination"):
        shares([stock()], method="fit")


@pytest.mark.parametrize(
    ("close", "buffer", "tick", "expected"),
    [
        (100, 0.5, 0.05, "100.50"),
        (99.99, 0.5, 0.05, "100.45"),
        (1234.5, 1, 1, "1246"),
        (0.07, 0, 0.05, "0.05"),
    ],
)
def test_limit_price_is_a_valid_price_and_never_above_the_buffer(close, buffer, tick, expected):
    assert limit_price(close, buffer, tick) == Decimal(expected)


numbers = st.lists(
    st.tuples(st.floats(1, 50_000), st.floats(5, 120), st.floats(0.5, 5000), st.floats(1, 100)),
    min_size=1,
    max_size=20,
)


@given(numbers, st.floats(1000, 5_000_000), st.sampled_from(["equal", "calm", "fit"]), st.floats(2, 100))
def test_never_spends_too_much(rows, amount, method, cap):
    stocks = [stock(f"S{i}", c, v, t, f) for i, (c, v, t, f) in enumerate(rows)]
    lines, _ = allocate(stocks, amount, method, cap, 0.5)
    assert sum(x.quantity * x.limit_price for x in lines) <= amount * (1 + 1e-9)
    for x, s in zip(lines, stocks, strict=True):
        assert x.quantity >= 0
        assert x.quantity * x.limit_price <= min(amount * cap / 100, s.turnover_cr * 1e5) * (1 + 1e-9)


def test_the_lowest_selling_price_is_valid_and_never_below_the_buffer():
    assert lowest_price(100, 0.5, 0.05) == Decimal("99.50") and lowest_price(33.33, 1, 0.05) == Decimal(
        "33.00"
    )


@pytest.mark.parametrize(
    ("price", "stop", "buffer", "tick"), [(100, 10, 2, 0.05), (1234.5, 7.5, 0, 0.1), (3, 1, 0, 0.01)]
)
def test_stop_loss_prices_are_valid_and_in_order(price, stop, buffer, tick):
    trigger, limit = stop_prices(price, stop, buffer, tick)
    assert 0 < limit < trigger < price and all(x % Decimal(str(tick)) == 0 for x in (trigger, limit))
    assert float(trigger) == pytest.approx(price * (1 - stop / 100), abs=tick)
```


**`tests/integration/test_orders.py`**

```python
"""The order-plan service against a real Postgres, with invented prices."""

import asyncio
import os
import uuid
from datetime import date, datetime, timedelta
from typing import ClassVar

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://unused")

from fastapi import HTTPException  # noqa: E402

from scout.common.contracts import AllocationRequest, LineReport, PlanDraft  # noqa: E402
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
            return [{"symbol": "AAA", "quantity": 5, "last_price": 100}]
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
```


## Test this step

```bash test
docker compose -f docker-compose.test.yml up -d --wait
.venv/bin/python -m pytest -q tests/unit/test_allocation.py
.venv/bin/python -m pytest -q -m integration tests/integration/test_orders.py
```

Expected: `16 passed` and then `13 passed`. One test tries hundreds of random cases and checks that the amount is never exceeded.

## Try it alone

Start market data with prices as in step 5. Then:

```bash
.venv/bin/python scripts/alone.py orders          # one terminal
.venv/bin/python scripts/alone.py call orders POST /v1/allocations \
  '{"picks": [{"symbol": "DEMO01"}, {"symbol": "DEMO26"}], "amount": 20000, "method": "calm", "max_share_pct": 60}'
```

You get shares, limit prices and the money left over. Check one line with a calculator: limit price × quantity = value.

Then a plan for a stop-loss 10% below the price, and one that must fail, because you hold only 10 shares:

```bash
.venv/bin/python scripts/alone.py call orders POST /v1/plans \
  '{"owner": "me", "idempotency_key": "try-stop-1", "kind": "stop", "price_buffer_pct": 2, "lines": [{"symbol": "DEMO01", "quantity": 10, "stop_pct": 10}]}'
.venv/bin/python scripts/alone.py call orders POST /v1/plans \
  '{"owner": "me", "idempotency_key": "try-sell-1", "kind": "sell", "lines": [{"symbol": "DEMO01", "quantity": 11}]}'
```

**Experiment:** set `max_share_pct` to 10. Most of the money stays unspent, and the notes say why.

## If it fails

| You see | Do this |
|---|---|
| HTTP 409, `no market data yet` | The database has no prices: it was created again or stopped. With market data running, run `scripts/alone.py load` |
| HTTP 409, `the prices are from …` | The prices are older than four days. Run `scripts/alone.py load` again |

## Done

```bash
git add . && git commit -m "Step 11: allocations and plans"
```
