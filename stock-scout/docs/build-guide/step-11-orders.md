# Step 11: Allocations and order plans

**Goal:** divide an amount over stocks, store plans to buy, sell or set stop-losses, and estimate the tax of a sale. This service cannot order anything: it has no connection to Kite.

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
    sector: str = ""
    size: str = ""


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
    sector: str = ""
    size: str = ""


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


def capped_shares(
    raw: list[float], cap: float, groups: list[str] | None = None, group_cap: float = 1.0
) -> list[float]:
    """Shares that add up to 1, none above the cap, and no group above its own cap. All shares grow
    together in proportion until a limit is reached, and who has reached one stays where he is. So what
    a capped stock gives up goes to the others. If all are capped, the rest stays unspent."""
    share, free = [0.0] * len(raw), set(range(len(raw)))
    names = groups or [""] * len(raw)
    limited = {g for g in names if g and group_cap < 1}
    while free:
        steps = [(1 - sum(share)) / sum(raw[i] for i in free)]
        steps += [(cap - share[i]) / raw[i] for i in free]
        for g in limited:
            members = [i for i in range(len(raw)) if names[i] == g]
            if growing := sum(raw[i] for i in members if i in free):
                steps.append((group_cap - sum(share[i] for i in members)) / growing)
        step = max(min(steps), 0.0)
        for i in free:
            share[i] += step * raw[i]
        if 1 - sum(share) <= 1e-12:
            break
        full = {
            g
            for g in limited
            if sum(x for x, n in zip(share, names, strict=True) if n == g) >= group_cap - 1e-12
        }
        free -= {i for i in free if share[i] >= cap - 1e-12 or names[i] in full}
    return share


def allocate(
    stocks: list[Candidate],
    amount: float,
    method: str,
    max_share_pct: float,
    buffer_pct: float,
    max_sector_pct: float = 100,
) -> tuple[list[Line], list[str]]:
    sectors = [s.sector for s in stocks]
    share = capped_shares(
        weights(stocks, method), min(1.0, max_share_pct / 100), sectors, min(1.0, max_sector_pct / 100)
    )
    price = [float(limit_price(s.close, buffer_pct, s.tick_size)) for s in stocks]
    ceiling = [min(amount * max_share_pct / 100, s.turnover_cr * 1e7 * MAX_SHARE_OF_TURNOVER) for s in stocks]
    target = [min(amount * w, c) for w, c in zip(share, ceiling, strict=True)]
    quantity = [int(t / p + 1e-9) for t, p in zip(target, price, strict=True)]
    # Whole shares leave money over. Spend it one share at a time where the target is missed by most.
    while True:
        value = [q * p for q, p in zip(quantity, price, strict=True)]
        spent = sum(value)

        def fits(i: int, value: list[float] = value) -> bool:
            sector = sum(v for v, s in zip(value, sectors, strict=True) if s == sectors[i])
            return not sectors[i] or sector + price[i] <= amount * max_sector_pct / 100

        room = [
            i for i in range(len(stocks))
            if spent + price[i] <= amount and (quantity[i] + 1) * price[i] <= ceiling[i]
            and value[i] < target[i] and fits(i)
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
        cost = quantity[i] * price[i]
        lines.append(
            Line(s.symbol, s.name, s.close, price[i], quantity[i], round(cost, 2), round(cost / amount * 100, 1),
                 "; ".join(notes), s.sector, s.size)
        )  # fmt: skip
    remarks = []
    if len(stocks) * max_share_pct < 100:
        remarks.append(
            f"With at most {max_share_pct:g}% per stock, {len(stocks)} stocks can use "
            f"{len(stocks) * max_share_pct:g}% of the amount. The rest stays unspent."
        )
    used: dict[str, float] = {}
    for sector, w in zip(sectors, share, strict=True):
        used[sector] = used.get(sector, 0) + w
    limit = max_sector_pct / 100
    full = sorted(name for name, w in used.items() if name and limit < 1 and w >= limit - 1e-9)
    if full:
        remarks.append(f"Held back to {max_sector_pct:g}% of the amount for one sector: {', '.join(full)}.")
    if max_sector_pct < 100 and not all(sectors):
        remarks.append(
            "The sector of some stocks is not known, so the limit for one sector does not see them."
        )
    if len(stocks) < 5:
        remarks.append("With fewer than five stocks, a single bad one weighs heavily.")
    return lines, remarks
```


The tax of a sale depends on when you bought. This file finds that out from your trades, and says so if it cannot:

**`scout/orders/sale_tax.py`**

```python
"""What tax would a sale cost, and would waiting make it cheaper?

Kite tells the average price of a holding but not when you bought it, and the tax depends on that. The
dates come from the tradebook that you import. If the shares bought and not yet sold there do not add
up to what you hold, for example after a split or because a file is missing, the dates are not used and
the answer names both cases instead of guessing.
"""

from collections import deque
from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any

from scout.common.tax import (
    RULES,
    Gains,
    Lot,
    TaxRules,
    add_months,
    gains_of,
    in_words,
    is_long,
    take,
    tax_on,
    tax_year,
    year_name,
)

WORTH_WAITING_DAYS = 90
SAME_QUANTITY = 1e-6
SAME_PRICE = 0.01  # the average price in the tradebook and at Kite may differ by 1%


def replay(
    trades: list[dict[str, Any]], today: date, rules: TaxRules = RULES
) -> tuple[dict[str, deque[Lot]], Gains, set[str]]:
    """Goes through your trades. Returns the shares that are left, with their dates; the gains of this
    financial year so far; and the stocks of which more was sold than bought in the files."""
    lots: dict[str, deque[Lot]] = {}
    made, unclear = Gains(), set[str]()
    for t in trades:
        symbol, day, n, price = t["symbol"], date.fromisoformat(str(t["day"])), t["quantity"], t["price"]
        mine = lots.setdefault(symbol, deque())
        if t["side"] == "buy":
            mine.append(Lot(day, n, price))
            continue
        sold = take(mine, n)
        if sum(x.quantity for x in sold) < n - SAME_QUANTITY:
            unclear.add(symbol)
        if tax_year(day) == tax_year(today):
            made = made.plus(gains_of(sold, price, day, rules))
    return lots, made, unclear


def known(lots: deque[Lot], holding: Mapping[str, Any]) -> bool:
    n = sum(x.quantity for x in lots)
    if not n or abs(n - holding["quantity"]) > SAME_QUANTITY:
        return False
    paid = sum(x.quantity * x.price for x in lots) / n
    return abs(paid / holding["average_price"] - 1) <= SAME_PRICE if holding["average_price"] else False


def estimate(
    wanted: Mapping[str, float],
    price: Mapping[str, float],
    holdings: Mapping[str, Mapping[str, Any]],
    trades: list[dict[str, Any]],
    today: date,
    rules: TaxRules = RULES,
) -> dict[str, Any]:
    lots, made, unclear = replay(trades, today, rules)
    lines, short_case, long_case = [], Gains(), Gains()
    for symbol, quantity in wanted.items():
        h, p = holdings[symbol], price[symbol]
        mine = lots.get(symbol, deque())
        if dated := known(mine, h):
            sold = take(deque(mine), quantity)
            g = gains_of(sold, p, today, rules)
            low = high = g
            still_short = [x for x in sold if not is_long(x.bought, today, rules)]
        else:
            gain = (p - h["average_price"]) * quantity
            high, low, still_short = Gains(short=gain), Gains(long=gain), []
        short_case, long_case = short_case.plus(high), long_case.plus(low)
        lines.append(
            {
                "symbol": symbol,
                "quantity": quantity,
                "gain": round((high.short + high.long), 2),
                "dates_known": dated,
                "short_quantity": round(sum(x.quantity for x in still_short), 4) if dated else None,
                "tax": round(tax_on(high, made, rules)),
                "tax_if_long": None if dated else round(tax_on(low, made, rules)),
                "wait": waiting(sold, still_short, p, made, today, rules) if dated else None,
            }
        )
    tax, best = tax_on(short_case, made, rules), tax_on(long_case, made, rules)
    all_dated = all(x["dates_known"] for x in lines)
    return {
        "year": year_name(tax_year(today)),
        "rules": in_words(rules),
        "tax": round(tax),
        "tax_if_long": None if all_dated else round(best),
        "gain": round(short_case.short + short_case.long, 2),
        "made_this_year": {"short": round(made.short), "long": round(made.long)},
        "trades_known": bool(trades),
        "incomplete": sorted(unclear),
        "lines": lines,
    }


def waiting(
    sold: list[Lot], still_short: list[Lot], price: float, made: Gains, today: date, rules: TaxRules
) -> dict[str, Any] | None:
    """The day from which the whole sale counts as long-term, if it is near and saves something. In a new
    financial year the ₹1.25 lakh begin again, so the gains made so far count only within this one."""
    if not still_short:
        return None
    day = max(add_months(x.bought, rules.long_after_months) for x in still_short) + timedelta(days=1)
    if (day - today).days > WORTH_WAITING_DAYS:
        return None
    before = made if tax_year(day) == tax_year(today) else Gains()
    saves = tax_on(gains_of(sold, price, today, rules), made, rules) - tax_on(
        gains_of(sold, price, day, rules), before, rules
    )
    return {"until": day, "saves": round(saves)} if saves >= 1 else None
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
from scout.common.contracts import AllocationRequest, LineReport, PlanDraft, TaxRequest
from scout.common.db import make_pool, ping
from scout.common.resilience import ResilientClient
from scout.common.service import create_app, require_internal
from scout.orders import sale_tax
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
            held.get(p.symbol, 0.0), rows[p.symbol].get("sector", ""), rows[p.symbol].get("size", ""),
        )
        for p in {p.symbol: p for p in req.picks}.values()
    ]  # fmt: skip
    try:
        lines, notes = allocate(
            stocks, req.amount, req.method, req.max_share_pct, req.price_buffer_pct, req.max_sector_pct
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    total = round(sum(x.value for x in lines), 2)
    return {
        "as_of": as_of, "method": req.method, "amount": req.amount, "total": total, "left": round(req.amount - total, 2),
        "lines": [asdict(x) for x in lines], "notes": notes,
        "limits": {"order": settings.max_order_inr, "plan": settings.max_plan_inr},
    }  # fmt: skip


@api.post("/tax")
async def tax_of_a_sale(req: TaxRequest) -> dict[str, Any]:
    """The capital gains tax of a sale that you only consider. Nothing is stored."""
    _, rows = await prices([x.symbol for x in req.lines])
    holdings = {h["symbol"]: h for h in await market.request("GET", "/v1/holdings")}
    for x in req.lines:
        have = holdings.get(x.symbol, {}).get("quantity", 0)
        if x.quantity > have:
            raise HTTPException(422, f"{x.symbol}: you hold {have:g}, not {x.quantity:g}")
    trades = await market.request("GET", "/v1/trades")
    wanted = {x.symbol: x.quantity for x in req.lines}
    price = {s: float(rows[s]["close"]) for s in wanted}
    return sale_tax.estimate(wanted, price, holdings, trades, datetime.now(IST).date())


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
from dataclasses import replace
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


def test_a_sector_has_its_own_limit():
    assert capped_shares([1, 1, 1, 1], 1, ["IT", "IT", "IT", "Power"], 0.4) == pytest.approx(
        [0.4 / 3] * 3 + [0.4]
    )
    assert capped_shares([1, 1], 1, ["IT", "IT"], 0.4) == pytest.approx([0.2, 0.2])  # the rest stays unspent
    assert capped_shares([1, 1], 1, ["", ""], 0.4) == pytest.approx([0.5, 0.5])  # not known, so not limited
    stocks = [replace(stock(n), sector=s) for n, s in (("A", "IT"), ("B", "IT"), ("C", "Power"), ("D", ""))]
    lines, notes = allocate(stocks, 100_000, "equal", 50, 0, 30)
    assert sum(x.value for x in lines[:2]) <= 30_000 and lines[2].value <= 30_000 and lines[3].value > 30_000
    assert any("Held back to 30%" in n and "IT" in n for n in notes) and any("not known" in n for n in notes)


@given(
    st.lists(st.tuples(st.floats(0.01, 100), st.sampled_from(["", "a", "b", "c"])), min_size=1, max_size=20),
    st.floats(0.02, 1),
    st.floats(0.02, 1),
)
def test_no_limit_is_ever_broken(rows, cap, group_cap):
    raw, groups = [r for r, _ in rows], [g for _, g in rows]
    share = capped_shares(raw, cap, groups, group_cap)
    assert sum(share) <= 1 + 1e-9 and all(0 <= x <= cap + 1e-9 for x in share)
    totals = {g: sum(x for x, n in zip(share, groups, strict=True) if n == g) for g in set(groups)}
    assert all(t <= group_cap + 1e-9 for g, t in totals.items() if g)
    if sum(share) < 1 - 1e-6:  # money is left only if everybody has reached a limit
        assert all(
            x >= cap - 1e-6 or (g and totals[g] >= group_cap - 1e-6)
            for x, g in zip(share, groups, strict=True)
        )
```


**`tests/unit/test_sale_tax.py`**

```python
from datetime import date

from scout.orders.sale_tax import estimate

TODAY = date(2026, 12, 28)


def trade(symbol, day, n, price, side="buy"):
    return {"symbol": symbol, "day": day, "side": side, "quantity": n, "price": price}


def ask(trades, *, quantity=10, have=10, average=100, price=200, symbol="A"):
    holdings = {symbol: {"symbol": symbol, "quantity": have, "average_price": average}}
    return estimate({symbol: quantity}, {symbol: price}, holdings, trades, TODAY)


def test_known_dates_give_one_answer():
    r = ask([trade("A", "2026-06-01", 10, 100)])
    assert (r["tax"], r["tax_if_long"], r["lines"][0]["short_quantity"]) == (200, None, 10)
    assert ask([trade("A", "2024-06-01", 10, 100)])["tax"] == 0  # long-term, and below the allowance


def test_without_trades_both_cases_are_named():
    r = ask([], price=20_000, average=100)
    assert (r["tax"], r["tax_if_long"], r["trades_known"]) == (
        39_800,
        round((199_000 - 125_000) * 0.125),
        False,
    )


def test_dates_are_not_used_if_the_trades_do_not_add_up():
    split = [trade("A", "2024-06-01", 5, 200)]  # 5 shares became 10
    assert not ask(split)["lines"][0]["dates_known"]
    assert not ask([trade("A", "2024-06-01", 10, 150)])["lines"][0]["dates_known"]  # another average price
    assert ask([trade("A", "2024-06-01", 10, 100.5)])["lines"][0]["dates_known"]


def test_gains_of_this_year_use_up_the_allowance_first():
    trades = [
        trade("B", "2024-01-01", 100, 1000),
        trade("B", "2026-05-01", 100, 2250, "sell"),  # exactly ₹1.25 lakh, long-term
        trade("A", "2024-06-01", 10, 100),
    ]
    r = ask(trades)
    assert r["made_this_year"] == {"short": 0, "long": 125_000} and r["tax"] == 125  # 12.5% of 1,000


def test_waiting_is_suggested_only_if_it_is_near_and_saves():
    near, far = ask([trade("A", "2026-01-20", 10, 100)]), ask([trade("A", "2026-06-01", 10, 100)])
    assert near["lines"][0]["wait"] == {"until": date(2027, 1, 21), "saves": 200}
    assert far["lines"][0]["wait"] is None
    assert ask([trade("A", "2026-01-20", 10, 100)], price=90)["lines"][0]["wait"] is None  # a loss


def test_a_loss_lowers_the_tax():
    trades = [
        trade("B", "2026-05-01", 10, 100), trade("B", "2026-06-01", 10, 300, "sell"), trade("A", "2026-06-01", 10, 100),
    ]  # fmt: skip
    assert ask(trades, price=50)["tax"] == -100


def test_sales_without_a_purchase_are_reported():
    assert ask([trade("C", "2026-05-01", 5, 100, "sell")])["incomplete"] == ["C"]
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
```


## Test this step

```bash test
docker compose -f docker-compose.test.yml up -d --wait
.venv/bin/python -m pytest -q tests/unit/test_allocation.py tests/unit/test_sale_tax.py
.venv/bin/python -m pytest -q -m integration tests/integration/test_orders.py
```

Expected: `25 passed` and then `14 passed`. One test tries hundreds of random cases and checks that the amount is never exceeded.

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

The tax if you sold these invented holdings today. DEMO02 would be cheaper in about a month; for DEMO04 the day of the purchase is missing, so you get two amounts:

```bash
.venv/bin/python scripts/alone.py call orders POST /v1/tax \
  '{"lines": [{"symbol": "DEMO02", "quantity": 20}, {"symbol": "DEMO04", "quantity": 40}]}'
```

**Experiment:** set `max_share_pct` to 10. Most of the money stays unspent, and the notes say why.

## If it fails

| You see | Do this |
|---|---|
| HTTP 422, `you hold 0` | `scripts/alone.py load` also sends the invented holdings |
| HTTP 409, `no market data yet` | The database has no prices: it was created again or stopped. With market data running, run `scripts/alone.py load` |
| HTTP 409, `the prices are from …` | The prices are older than four days. Run `scripts/alone.py load` again |

## Done

```bash
git add . && git commit -m "Step 11: allocations and plans"
```
