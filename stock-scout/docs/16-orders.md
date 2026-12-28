# 16 Orders: buy, sell, stop-loss

This guide takes you from a result to an order, and out of a position again. **Orders cost real money.** Read it to the end before you switch practice mode off.

```mermaid
flowchart LR
  R["Result<br/>tick stocks"] --> A["Allocation<br/>shares, limit prices"] --> P["Plan<br/>waits 16 hours"]
  H["Holdings<br/>sale or stop-loss"] --> P
  P --> D["Order desk<br/>live price, cash, shares, fees"] --> C["You type<br/>BUY 3, SELL 1 or STOP 2"] --> K["Kite CLI"]
  K --> B["Order book and triggers<br/>filled, rejected, waiting"]
```

Everything up to the plan runs in Docker, which has no Kite session. The order desk and Kite CLI run on your computer. **Every plan needs your typed confirmation,** also sales and stop-losses.

## 1. Try it in practice mode

```bash
kite auth login
scripts/sync.sh
scripts/desk.sh
```

The last command prints an address and opens it. Leave that window open.

1. On the Stock Scout page, run a screen, tick stocks and enter an amount under **Prepare orders**.
2. Press **Suggest allocation**. Change the number of shares if you like.
3. Press **Send to order desk**.
4. In the order desk, press **Refresh**, then **Review**.
5. Untick what you do not want, type the words shown, such as `TEST 3`, and press the button.

Then do the same with **Holdings**: enter a number under "Sell shares", or tick a stop-loss.

In practice mode Kite CLI checks every order as a dry run. Nothing is sent, and the plan stays open, so you can repeat the exercise. You need a valid Kite session, because the desk asks for live prices. The demo stocks do not exist at Kite, so with them the review shows "not a share that Kite knows on NSE".

## 2. How an amount is divided

| Choice | Rule |
|---|---|
| The same amount for each | Equal parts |
| More for calmer stocks | In proportion to 1 ÷ volatility over 63 sessions |
| More for a better fit | In proportion to the fit; only for a combination of strategies |

Then the limits apply: the largest share for one stock (25% unless you change it), the largest share for one sector (40%), 1% of what the stock trades on an average day, and whole shares. What cannot be spent within these limits stays unspent. The limit price is the price plus 0.5%, rounded down to a valid price step. The price is the live one if the live program runs (guide 17), otherwise the last close.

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


## 3. The order desk

**`scout/desk/kite_trade.py`**

```python
"""The only code in this project that can place an order.

It knows three things: buy shares on NSE for delivery, sell shares that you hold, and set a
stop-loss for them. Always with a limit price, never intraday, never derivatives, never at any
price. Everything else that `kite` could do has no path through this file.
"""

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from typing import Any, ClassVar

from scout.collector.kite_cli import READ_COMMANDS, KiteCli, KiteError, LoginRequired
from scout.common.resilience import RateLimiter

SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9&\-]{0,29}")  # cannot start with a dash and pass as an option
TAG = re.compile(r"[a-zA-Z0-9]{8,20}")


class Unknown(KiteError):
    """The answer got lost. The order may or may not exist: look before doing anything else."""


@dataclass(frozen=True)
class Order:
    symbol: str
    quantity: int
    limit: Decimal
    tag: str  # our own mark, by which the order can be found again
    variety: str  # regular, or amo for the time when the exchange is closed
    side: str = "BUY"

    def __post_init__(self) -> None:
        ok = (
            SYMBOL.fullmatch(self.symbol) and TAG.fullmatch(self.tag) and self.variety in ("regular", "amo")
            and type(self.quantity) is int and self.quantity > 0 and self.limit > 0 and self.side in ("BUY", "SELL")
        )  # fmt: skip
        if not ok:
            raise ValueError("not a valid order")

    @property
    def value(self) -> Decimal:
        return self.limit * self.quantity


@dataclass(frozen=True)
class Stop:
    """A trigger that waits at Zerodha for up to a year. If the price falls to it, Zerodha sends a sell
    order with the limit price. Kite calls this a GTT, "good till triggered"."""

    symbol: str
    quantity: int
    trigger: Decimal
    limit: Decimal
    price_now: Decimal
    tag: str  # GTTs carry no mark. This one only names the entry in our journal

    def __post_init__(self) -> None:
        ok = (
            SYMBOL.fullmatch(self.symbol) and TAG.fullmatch(self.tag) and type(self.quantity) is int
            and self.quantity > 0 and 0 < self.limit < self.trigger < self.price_now
        )  # fmt: skip
        if not ok:
            raise ValueError(
                "not a valid stop-loss: the limit must be below the trigger, and that below the price"
            )

    @property
    def value(self) -> Decimal:
        return self.limit * self.quantity


@dataclass(frozen=True)
class Owned:
    sellable: int  # delivered to your account and not pledged; shares bought yesterday are not in it
    authorised: int  # released for sale at CDSL today


def variety_at(now: datetime) -> str | None:
    """Which kind of order Zerodha takes at this time (IST), or None. Kite has the last word, for
    example on public holidays, which are not known here."""
    t, weekday = now.time(), now.weekday() < 5
    if weekday and time(9, 15) <= t < time(15, 30):
        return "regular"
    if time(1, 0) <= t < time(5, 30):  # maintenance
        return None
    if not weekday or t >= time(16, 0) or t < time(8, 58):
        return "amo"
    return None


class TradingKite(KiteCli):
    allowed: ClassVar[set[tuple[str, ...]]] = READ_COMMANDS | {
        ("user", "margins"),
        ("market", "ltp"),
        ("market", "resolve"),
        ("margins", "charges"),
        ("orders", "list"),
        ("gtt", "list"),
    }

    def __init__(self, binary: str = "kite") -> None:
        super().__init__(binary, retries=1)
        self.pace = RateLimiter(2)  # far below Kite's 10 orders a second

    # ---------- reading ----------
    def last_prices(self, symbols: list[str]) -> dict[str, Decimal]:
        got = self._run(("market", "ltp"), *(f"NSE:{s}" for s in symbols))
        return {k.removeprefix("NSE:"): Decimal(str(v["last_price"])) for k, v in got.items()}

    def tick_size(self, symbol: str) -> Decimal | None:
        """From Kite's own list, or None if the symbol is not an NSE share."""
        try:
            got = self._run(("market", "resolve"), f"NSE:{symbol}", timeout=300)
        except KiteError:
            return None
        found = [
            m
            for m in got.get("matches", [])
            if m.get("tradingsymbol") == symbol and m.get("exchange") == "NSE"
        ]
        return Decimal(str(found[0]["tick_size"])) if found and found[0].get("tick_size") else None

    def cash(self) -> Decimal:
        got = self._run(("user", "margins"), "--segment", "equity")
        got = got.get("equity", got)
        return Decimal(str(got["available"]["live_balance"]))

    def owned(self) -> dict[str, Owned]:
        """What can be sold today. Counted carefully: shares that are not delivered yet are left out."""
        found = {}
        for h in self._run(("portfolio", "holdings")):
            if h.get("product", "CNC") == "CNC":
                delivered = min(
                    int(h.get("quantity", 0)), int(h.get("realised_quantity", h.get("quantity", 0)))
                )
                found[h["tradingsymbol"]] = Owned(max(0, delivered), int(h.get("authorised_quantity") or 0))
        return found

    def charges(self, orders: list[Order]) -> Decimal:
        """Taxes and fees as Kite calculates them. This is a calculator: it places nothing."""
        body = [
            {"order_id": o.tag, "exchange": "NSE", "tradingsymbol": o.symbol, "transaction_type": o.side,
             "variety": "regular", "product": "CNC", "order_type": "LIMIT", "quantity": o.quantity,
             "average_price": float(o.limit)}
            for o in orders
        ]  # fmt: skip
        got = self._run(("margins", "charges"), "--input-json", json.dumps(body))
        return sum((Decimal(str(x["charges"]["total"])) for x in got), Decimal(0))

    def orders_by_tag(self) -> dict[str, dict[str, Any]]:
        return {o["tag"]: o for o in self._run(("orders", "list")) if o.get("tag")}

    def triggers(self) -> list[dict[str, Any]]:
        """All triggers on the account that sell a share, also those that you set in Kite yourself."""
        return [
            {
                "id": str(g["id"]), "symbol": g["condition"]["tradingsymbol"], "status": g["status"],
                "trigger": min(Decimal(str(v)) for v in g["condition"]["trigger_values"]),
                "quantity": int(g["orders"][0]["quantity"]),
                "problem": next((r["order_result"].get("rejection_reason") or "" for o in g["orders"]
                                 if (r := o.get("result")) and r.get("order_result")), ""),
            }
            for g in self._run(("gtt", "list"))
            if g["condition"]["exchange"] == "NSE" and any(o["transaction_type"] == "SELL" for o in g["orders"])
        ]  # fmt: skip

    # ---------- writing ----------
    def place(self, o: Order, *, live: bool) -> str | None:
        """Sends one order and returns its ID. Without `live`, kite only checks and prints the request."""
        got = self._write([
            "orders", "place", "--variety", o.variety, "--exchange", "NSE",
            "--tradingsymbol", o.symbol, "--transaction-type", o.side, "--order-type", "LIMIT",
            "--product", "CNC", "--validity", "DAY", "--quantity", str(o.quantity), "--price", format(o.limit, "f"),
            "--tag", o.tag,
        ], "order_id", live=live)  # fmt: skip
        return got

    def place_stop(self, s: Stop, *, live: bool) -> str | None:
        """Sets one stop-loss and returns the ID of the trigger."""
        condition = {"exchange": "NSE", "tradingsymbol": s.symbol, "trigger_values": [float(s.trigger)],
                     "last_price": float(s.price_now)}  # fmt: skip
        order = {"exchange": "NSE", "tradingsymbol": s.symbol, "transaction_type": "SELL", "quantity": s.quantity,
                 "order_type": "LIMIT", "product": "CNC", "price": float(s.limit)}  # fmt: skip
        return self._write([
            "gtt", "place", "--type", "single",
            "--condition-json", json.dumps(condition), "--orders-json", json.dumps([order]),
        ], "trigger_id", live=live)  # fmt: skip

    def _write(self, command: list[str], id_field: str, *, live: bool) -> str | None:
        """Never retried: after a lost answer, a second attempt could buy or sell twice."""
        argv = [self.binary, "--json", *command, "--confirm" if live else "--dry-run"]
        self.pace.wait()
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)  # noqa: S603
        except subprocess.TimeoutExpired:
            raise Unknown("Kite did not answer in time") from None
        try:
            got = json.loads(done.stdout)
        except json.JSONDecodeError:
            raise (Unknown if done.returncode != 2 else KiteError)(
                f"unexpected answer: {done.stderr[:200]}"
            ) from None
        if done.returncode == 0:
            if not live:
                if got.get("dry_run") is not True:
                    raise Unknown("kite did not confirm that this was a dry run")
                return None
            if isinstance(got, dict) and got.get(id_field):
                return str(got[id_field])
            raise Unknown("Kite accepted the request but returned no number")
        error = got.get("error", {})
        kind, message = error.get("type", "Error"), error.get("message", "rejected")
        if kind == "MissingSession" or "auth login" in message or "TokenException" in message:
            raise LoginRequired("sign in with `kite auth login`")
        # Only an explicit answer from Kite proves that there is no order. Anything else is unknown.
        answered = kind.endswith("Exception") or kind == "CloudflareBlocked"  # the latter never reached Kite
        if answered and kind not in ("NetworkException", "GeneralException", "DataException"):
            raise KiteError(message)
        raise Unknown(message)
```


This file knows three things: buy for delivery on NSE, sell shares that you hold, and set a stop-loss for them. Always with a limit price. Intraday trades, short sales, futures, options and market orders have no code.

**`scout/desk/journal.py`**

```python
"""What the desk has sent, in a small database file on your computer.

The entry is written BEFORE the order is sent, under a tag that depends only on plan and line. A
second attempt for the same line fails here, whatever happened in between: a double click, a crash,
or two desks.
"""

import hashlib
import pathlib
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal
from typing import Any

from scout.desk.kite_trade import Order, Stop


def tag_for(plan_id: str, line: int) -> str:
    return "ss" + hashlib.sha256(f"{plan_id}:{line}".encode()).hexdigest()[:16]


class AlreadySent(Exception):
    pass


class Journal:
    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._open()) as db, db:
            db.execute(
                """create table if not exists orders (
                     tag text primary key, plan_id text not null, line integer not null, day text not null,
                     symbol text not null, quantity integer not null, limit_price text not null,
                     state text not null, order_id text, message text not null default '',
                     kind text not null default 'buy', trigger_price text)"""
            )

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("pragma synchronous = full")  # on disk before we go on
        return db

    def begin(
        self, plan_id: str, line: int, o: Order | Stop, day: date, day_limit: Decimal, kind: str = "buy"
    ) -> None:
        """Notes the intention. Checks the day's total in the same step, so two desks cannot both pass.
        A stop-loss has no daily limit: it only acts if the price falls."""
        with closing(self._open()) as db:
            db.isolation_level = None
            db.execute("begin immediate")
            try:
                if kind != "stop" and self._total(db, day, kind) + o.value > day_limit:
                    raise ValueError(f"the limit of ₹{day_limit:,} a day would be exceeded")
                trigger = str(o.trigger) if isinstance(o, Stop) else None
                db.execute(
                    "insert into orders (tag, plan_id, line, day, symbol, quantity, limit_price, state, kind, "
                    "trigger_price) values (?, ?, ?, ?, ?, ?, ?, 'sending', ?, ?)",
                    (
                        o.tag,
                        plan_id,
                        line,
                        day.isoformat(),
                        o.symbol,
                        o.quantity,
                        str(o.limit),
                        kind,
                        trigger,
                    ),
                )
                db.execute("commit")
            except sqlite3.IntegrityError:
                db.execute("rollback")
                raise AlreadySent(f"{o.symbol} was sent before") from None
            except BaseException:
                db.execute("rollback")
                raise

    def update(self, tag: str, state: str, order_id: str | None = None, message: str = "") -> None:
        with closing(self._open()) as db, db:
            db.execute(
                "update orders set state = ?, order_id = coalesce(?, order_id), message = ? where tag = ?",
                (state, order_id, message[:500], tag),
            )

    @staticmethod
    def _total(db: sqlite3.Connection, day: date, kind: str) -> Decimal:
        rows = db.execute(
            "select quantity, limit_price from orders where day = ? and kind = ? "
            "and state not in ('rejected', 'cancelled')",
            (day.isoformat(), kind),
        )
        return sum((Decimal(r["limit_price"]) * r["quantity"] for r in rows), Decimal(0))

    def total(self, day: date, kind: str = "buy") -> Decimal:
        """The value of everything bought or sold from here on that day."""
        with closing(self._open()) as db:
            return self._total(db, day, kind)

    def being_sold(self, day: date) -> dict[str, int]:
        """Shares in sales of the day that Kite may not have taken off the holdings yet."""
        with closing(self._open()) as db:
            rows = db.execute(
                "select symbol, sum(quantity) as n from orders where day = ? and kind = 'sell' "
                "and state in ('sending', 'submitted', 'unknown') group by symbol",
                (day.isoformat(),),
            )
            return {r["symbol"]: r["n"] for r in rows}

    def unfinished(self) -> list[dict[str, Any]]:
        with closing(self._open()) as db:
            rows = db.execute(
                "select * from orders where state in ('sending', 'submitted', 'unknown', 'active') order by rowid"
            )
            return [dict(r) for r in rows]

    def recent(self) -> list[dict[str, Any]]:
        with closing(self._open()) as db:
            return [dict(r) for r in db.execute("select * from orders order by rowid desc limit 50")]
```


**`scout/desk/desk.py`**

```python
"""Reviews a plan with live data, and places it after confirmation.

There are three kinds of plans: buy, sell what you hold, and stop-losses for what you hold.
"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import structlog

from scout.collector.kite_cli import KiteError, LoginRequired
from scout.common.resilience import CircuitOpenError
from scout.desk.journal import AlreadySent, Journal, tag_for
from scout.desk.kite_trade import Order, Owned, Stop, TradingKite, Unknown, variety_at

log = structlog.get_logger()
IST = ZoneInfo("Asia/Kolkata")
WORD = {"buy": "BUY", "sell": "SELL", "stop": "STOP"}
CDSL = "without DDPI, authorise the shares at CDSL (Kite, Holdings, Authorise) on that day, or the sale is rejected"
MAX_MOVE = Decimal("0.05")  # a price that moved by more than 5% since the plan needs a new plan


class Refused(Exception):
    """The desk will not place this. The message says why."""


@dataclass(frozen=True)
class Limits:
    order: Decimal
    day: Decimal
    sell_order: Decimal = Decimal(100_000)
    sell_day: Decimal = Decimal(200_000)

    def one(self, kind: str) -> Decimal:
        return self.order if kind == "buy" else self.sell_order

    def whole_day(self, kind: str) -> Decimal:
        return self.day if kind == "buy" else self.sell_day


@dataclass
class ReviewLine:
    line: int
    symbol: str
    name: str
    quantity: int
    last_close: Decimal
    limit: Decimal
    live: Decimal | None
    value: Decimal
    trigger: Decimal | None = None  # only for a stop-loss
    blocked: str = ""  # why this line cannot be placed
    warning: str = ""


@dataclass
class Review:
    plan_id: str
    kind: str
    live: bool
    variety: str | None
    cash: Decimal | None
    charges: Decimal | None
    lines: list[ReviewLine]
    blocked: str = ""
    spent_today: Decimal = Decimal(0)
    digest: str = field(default="")

    def seal(self) -> None:
        """A fingerprint of exactly what you see. If anything differs when you confirm, nothing is placed."""
        shown = [
            self.plan_id,
            self.kind,
            self.live,
            self.variety,
            *([x.line, x.symbol, x.quantity, str(x.limit), str(x.trigger)] for x in self.lines),
        ]
        self.digest = hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:24]


def phrase(orders: int, *, live: bool, kind: str = "buy") -> str:
    return f"{WORD[kind] if live else 'TEST'} {orders}"


class Gateway:
    """The desk's view of the system in Docker: read plans, reserve one, report what happened."""

    def __init__(self, url: str, key: str) -> None:
        self.http = httpx.Client(base_url=url, headers={"authorization": f"Bearer {key}"}, timeout=30)

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        try:
            r = self.http.request(method, f"/api/desk{path}", json=body)
        except httpx.HTTPError:
            raise Refused("Stock Scout does not answer. Is it running?") from None
        if r.status_code >= 400:
            raise Refused(
                str(r.json().get("detail", "refused"))
                if "json" in r.headers.get("content-type", "")
                else "refused"
            )
        return r.json()

    def plans(self) -> list[dict[str, Any]]:
        return self._call("GET", "/plans")

    def claim(self, plan_id: str) -> None:
        self._call("POST", f"/plans/{plan_id}/claim")

    def report(self, plan_id: str, line: int, state: str, order_id: str | None, message: str) -> None:
        try:
            self._call(
                "PUT",
                f"/plans/{plan_id}/lines/{line}",
                {"state": state, "order_id": order_id, "message": message[:500]},
            )
        except Refused as exc:  # the journal has it; the page in Docker is only a mirror
            log.warning("report_failed", plan=plan_id, line=line, error=str(exc))


class Desk:
    def __init__(
        self, kite: TradingKite, gateway: Gateway, journal: Journal, limits: Limits, *, live: bool, ddpi: bool = False,
        now: Callable[[], datetime] = lambda: datetime.now(IST),
    ) -> None:  # fmt: skip
        self.kite, self.gateway, self.journal = kite, gateway, journal
        self.limits, self.live, self.ddpi, self.now = limits, live, ddpi, now

    def plan(self, plan_id: str) -> dict[str, Any]:
        found = next((p for p in self.gateway.plans() if p["id"] == plan_id), None)
        if found is None:
            raise Refused("this plan is not waiting any more")
        return found

    def review(self, plan_id: str) -> Review:
        plan, now = self.plan(plan_id), self.now()
        kind = plan.get("kind", "buy")
        lines = []
        for x in plan["lines"]:
            limit, trigger = Decimal(x["limit_price"]).normalize(), x.get("trigger_price")
            lines.append(
                ReviewLine(x["line"], x["symbol"], x["name"], x["quantity"], Decimal(x["last_close"]), limit, None,
                           limit * x["quantity"], Decimal(trigger).normalize() if trigger else None)
            )  # fmt: skip
        r = Review(
            plan_id, kind, self.live, "gtt" if kind == "stop" else variety_at(now), None, None, lines,
            spent_today=self.journal.total(now.date(), kind),
        )  # fmt: skip
        if r.variety is None:
            r.blocked = "Zerodha takes no orders at this time. Try again during market hours or after 16:00."
        try:
            live = self.kite.last_prices([x.symbol for x in lines])
            if kind == "buy":
                r.cash = self.kite.cash()
                owned, triggers = {}, []
            else:
                owned, triggers = self.kite.owned(), self.kite.triggers()
        except (LoginRequired, CircuitOpenError):
            r.blocked = "Kite has no valid session. Run `kite auth login` in a terminal, then reload."
            r.seal()
            return r
        except KiteError as exc:
            r.blocked = f"Kite does not answer: {exc}"
            r.seal()
            return r
        for x in lines:
            x.live = live.get(x.symbol)
            self._check_price(x, kind)
            if kind != "buy" and not x.blocked:
                waiting = [t for t in triggers if t["symbol"] == x.symbol and t["status"] == "active"]
                self._check_holding(x, kind, owned.get(x.symbol, Owned(0, 0)), waiting)
        open_lines = [x for x in lines if not x.blocked]
        if open_lines and kind != "stop":
            try:
                r.charges = self.kite.charges(
                    [self._order(plan_id, x, r.variety or "regular", kind) for x in open_lines]
                )
            except KiteError:
                r.charges = None  # shown as "not available"; it does not decide anything
        r.seal()
        return r

    def _check_price(self, x: ReviewLine, kind: str) -> None:
        tick, limit = self.kite.tick_size(x.symbol), self.limits.one(kind)
        if tick is None or x.live is None:
            x.blocked = "not a share that Kite knows on NSE"
        elif x.limit % tick != 0 or (x.trigger or Decimal(0)) % tick != 0:
            x.blocked = f"the price is not a multiple of {tick.normalize():f}; make a new plan after a sync"
        elif abs(x.live / x.last_close - 1) > MAX_MOVE:
            x.blocked = "the price moved by more than 5% since the plan"
        elif x.value > limit:
            x.blocked = f"above your limit of ₹{limit:,} per order"
        elif kind == "stop" and (x.trigger is None or not x.limit < x.trigger < x.live * Decimal("0.995")):
            x.blocked = "the trigger is too close to the price now, or above it"
        elif kind == "buy" and x.live > x.limit:
            x.warning = "the price is above your limit, so the order will wait and may not be filled"
        elif kind == "sell" and x.live < x.limit:
            x.warning = "the price is below your limit, so the order will wait and may not be filled"

    def _check_holding(self, x: ReviewLine, kind: str, have: Owned, waiting: list[dict[str, Any]]) -> None:
        free = have.sellable - self.journal.being_sold(self.now().date()).get(x.symbol, 0)
        ids = ", ".join(t["id"] for t in waiting)
        warnings = [x.warning] if x.warning else []
        if x.quantity > free:
            x.blocked = f"only {max(0, free)} delivered shares can be sold; shares bought yesterday are not among them"
        elif kind == "stop" and waiting:
            x.blocked = (
                f"Kite already has a trigger that sells this share (number {ids}). Delete it there first"
            )
        elif kind == "sell" and waiting:
            warnings.append(
                f"a trigger for this share waits in Kite (number {ids}). Delete it after the sale"
            )
        if not self.ddpi and (kind == "stop" or have.authorised < x.quantity):
            warnings.append(CDSL)
        x.warning = "; ".join(warnings)

    @staticmethod
    def _order(plan_id: str, x: ReviewLine, variety: str, kind: str) -> Order:
        return Order(x.symbol, x.quantity, x.limit, tag_for(plan_id, x.line), variety, WORD[kind])

    @staticmethod
    def _stop(plan_id: str, x: ReviewLine) -> Stop:
        assert x.trigger is not None and x.live is not None
        return Stop(x.symbol, x.quantity, x.trigger, x.limit, x.live, tag_for(plan_id, x.line))

    def _build(self, plan_id: str, x: ReviewLine, r: Review) -> Order | Stop:
        return (
            self._stop(plan_id, x) if r.kind == "stop" else self._order(plan_id, x, r.variety or "", r.kind)
        )

    def _hand_over(self, o: Order | Stop, *, live: bool) -> str | None:
        return self.kite.place_stop(o, live=live) if isinstance(o, Stop) else self.kite.place(o, live=live)

    def place(self, plan_id: str, chosen: list[int], digest: str, typed: str) -> list[dict[str, Any]]:
        """Places the chosen lines. Everything is checked again, on fresh data, before the first order."""
        r = self.review(plan_id)
        if r.blocked:
            raise Refused(r.blocked)
        if r.digest != digest:
            raise Refused("something changed since you looked. Review the plan again")
        lines = [x for x in r.lines if x.line in set(chosen)]
        if not lines or len(lines) != len(set(chosen)):
            raise Refused("choose at least one order")
        if bad := [x.symbol for x in lines if x.blocked]:
            raise Refused(f"cannot be placed: {', '.join(bad)}")
        words = phrase(len(lines), live=self.live, kind=r.kind)
        if typed.strip().upper() != words:
            raise Refused(f"type {words} to confirm")
        total = sum((x.value for x in lines), Decimal(0))
        day_limit = self.limits.whole_day(r.kind)
        if r.kind != "stop" and r.spent_today + total > day_limit:
            raise Refused(f"above your limit of ₹{day_limit:,} a day (₹{r.spent_today:,.0f} used)")
        if r.cash is not None and total > r.cash:
            raise Refused(f"needs ₹{total:,.0f}, but only ₹{r.cash:,.0f} is available")
        assert r.variety
        if not self.live:
            return [self._practice(plan_id, x, r) for x in lines]
        self.gateway.claim(plan_id)  # from here on nobody else can use this plan
        for x in r.lines:
            if x not in lines:
                self.gateway.report(plan_id, x.line, "skipped", None, x.blocked or "not chosen")
        done: list[dict[str, Any]] = []
        stop = ""
        for x in lines:
            if stop:
                state, order_id, message = "skipped", None, stop
                self.gateway.report(plan_id, x.line, state, order_id, message)
            else:
                state, order_id, message = self._send(plan_id, x, r)
                if state == "unknown":  # do not pile orders onto a connection that loses answers
                    stop = "not sent, because the answer to an earlier order was lost"
                elif message.startswith("sign in"):
                    stop = "not sent, because the Kite session ended"
            done.append({"symbol": x.symbol, "state": state, "order_id": order_id, "message": message})
        return done

    def _practice(self, plan_id: str, x: ReviewLine, r: Review) -> dict[str, Any]:
        try:
            self._hand_over(self._build(plan_id, x, r), live=False)
            state, message = "tested", "Kite CLI accepts this order. Nothing was sent."
        except KiteError as exc:
            state, message = "rejected", str(exc)
        return {"symbol": x.symbol, "state": state, "order_id": None, "message": message}

    def _send(self, plan_id: str, x: ReviewLine, r: Review) -> tuple[str, str | None, str]:
        o = self._build(plan_id, x, r)
        order_id: str | None = None
        try:
            self.journal.begin(plan_id, x.line, o, self.now().date(), self.limits.whole_day(r.kind), r.kind)
        except (AlreadySent, ValueError) as exc:
            return "skipped", None, str(exc)
        try:
            order_id = self._hand_over(o, live=True)
            if r.kind == "stop":
                state, message = "active", f"Waits at Zerodha for a price of ₹{x.trigger} or less."
            else:
                state, message = "submitted", "Kite has the order. Refresh to see whether it was filled."
        except Unknown as exc:
            state, message = (
                "unknown",
                f"{exc}. Check in Kite whether the order exists. It is not sent again.",
            )
        except KiteError as exc:  # also LoginRequired
            state, message = "rejected", str(exc)
        self.journal.update(o.tag, state, order_id, message)
        self.gateway.report(plan_id, x.line, state, order_id, message)
        log.info(
            "order",
            kind=r.kind,
            symbol=o.symbol,
            quantity=o.quantity,
            limit=str(o.limit),
            state=state,
            order_id=order_id,
        )
        return state, order_id, message

    def refresh(self) -> list[dict[str, Any]]:
        """Finds our orders in Kite's order book by their tag, and our stop-losses among the triggers, and
        updates journal and page. This also settles orders whose answer was lost."""
        waiting = self.journal.unfinished()
        stops = [j for j in waiting if j["kind"] == "stop"]
        orders = [j for j in waiting if j["kind"] != "stop"]
        book = self.kite.orders_by_tag() if orders else {}
        triggers = self.kite.triggers() if stops else []
        today = self.now().date().isoformat()
        for j in waiting:
            found = self._find_stop(j, triggers) if j["kind"] == "stop" else self._find_order(j, book)
            if found is None and j["state"] in ("sending", "unknown") and j["day"] == today:
                found = "unknown", None, "Kite does not list it. Check in Kite before you try again"
            if found and found[0] != "gone":
                state, order_id, message = found
                self.journal.update(j["tag"], state, order_id, message)
                self.gateway.report(j["plan_id"], j["line"], state, order_id, message)
        return self.journal.recent()

    @staticmethod
    def _find_order(j: dict[str, Any], book: dict[str, dict[str, Any]]) -> tuple[str, str | None, str] | None:
        if (o := book.get(j["tag"])) is None:
            return None  # the order book holds only the current day
        state = {"COMPLETE": "filled", "REJECTED": "rejected", "CANCELLED": "cancelled"}
        message = o.get("status_message") or o["status"].lower()
        return state.get(o["status"], "submitted"), str(o["order_id"]), message

    @staticmethod
    def _find_stop(j: dict[str, Any], triggers: list[dict[str, Any]]) -> tuple[str, str | None, str] | None:
        """By its number, or if that was lost, by share, quantity and trigger price."""
        same = [
            t for t in triggers
            if (t["id"] == j["order_id"] if j["order_id"] else (t["symbol"], t["quantity"], t["trigger"])
                == (j["symbol"], j["quantity"], Decimal(j["trigger_price"])))
        ]  # fmt: skip
        if not same:
            return None
        t = max(same, key=lambda t: int(t["id"]))
        if t["status"] == "active":
            return (
                "active",
                t["id"],
                f"Waits at Zerodha for a price of ₹{t['trigger'].normalize():f} or less.",
            )
        if t["status"] == "triggered":
            told = t["problem"] or "Look in Kite whether the sale was filled"
            return "triggered", t["id"], f"The price reached the trigger. {told}"
        return "cancelled", t["id"], f"Kite reports: {t['status']}"
```


**`scout/desk/app.py`**

```python
"""The order desk: a small page on your own computer, outside Docker, next to your Kite session.

  scripts/desk.sh

Only this program can place orders. It listens on 127.0.0.1, and every start creates a new secret
that is part of the address it opens. Without DESK_LIVE=true it only practises.
"""

import hmac
import pathlib
import secrets
import webbrowser
from dataclasses import asdict
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from scout.collector.kite_cli import KiteError
from scout.common.resilience import CircuitOpenError
from scout.common.service import configure_logging
from scout.desk.desk import Desk, Gateway, Limits, Refused, phrase
from scout.desk.journal import Journal
from scout.desk.kite_trade import TradingKite

STATIC = pathlib.Path(__file__).parent / "static"


class DeskSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    port: int = 8080  # of the system in Docker
    desk_port: int = 8090
    desk_key: str = Field(min_length=24)
    desk_live: bool = False
    desk_max_order_inr: Decimal = Decimal(25_000)
    desk_max_day_inr: Decimal = Decimal(100_000)
    desk_max_sell_order_inr: Decimal = Decimal(100_000)  # also for one stop-loss
    desk_max_sell_day_inr: Decimal = Decimal(200_000)
    desk_has_ddpi: bool = False  # true if you gave Zerodha a DDPI, so that no daily authorisation is needed
    desk_journal: pathlib.Path = pathlib.Path.home() / ".local/share/stock-scout/orders.db"
    kite_bin: str = "kite"


class Confirmation(BaseModel):
    lines: list[int] = Field(min_length=1, max_length=20)
    digest: str = Field(max_length=40)
    typed: str = Field(max_length=40)


def create_desk(desk: Desk, token: str, port: int) -> FastAPI:
    app = FastAPI(title="order desk", docs_url=None, redoc_url=None, openapi_url=None)
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    @app.middleware("http")
    async def protect(request: Request, call_next: Any) -> Response:
        # A web page elsewhere could point its own name at 127.0.0.1. Its Host header gives it away.
        if request.headers.get("host") not in hosts:
            return JSONResponse({"detail": "wrong address"}, status_code=421)
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    def authorised(x_desk_token: Annotated[str, Header()] = "") -> None:
        # A header, not a cookie: cookies of 127.0.0.1 would also be sent to the containers.
        if not hmac.compare_digest(x_desk_token.encode(), token.encode()):
            raise HTTPException(401, "open the desk with the address that scripts/desk.sh printed")

    @app.exception_handler(Refused)
    async def refused(_: Request, exc: Refused) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(KiteError)
    async def kite_failed(_: Request, exc: KiteError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.exception_handler(CircuitOpenError)
    async def kite_paused(_: Request, __: CircuitOpenError) -> JSONResponse:
        return JSONResponse({"detail": "Kite failed repeatedly. Wait a minute."}, status_code=503)

    guard = [Depends(authorised)]

    # These functions are not async: FastAPI runs them in threads, because kite takes a moment.
    @app.get("/api/plans", dependencies=guard)
    def plans() -> dict[str, Any]:
        limits = asdict(desk.limits)
        return {"live": desk.live, "plans": desk.gateway.plans(), "limits": limits}

    @app.get("/api/plans/{plan_id}", dependencies=guard)
    def review(plan_id: UUID) -> dict[str, Any]:
        r = desk.review(str(plan_id))
        return asdict(r) | {"phrase": phrase(0, live=desk.live, kind=r.kind).split()[0]}

    @app.post("/api/plans/{plan_id}/place", dependencies=guard)
    def place(plan_id: UUID, c: Confirmation) -> list[dict[str, Any]]:
        return desk.place(str(plan_id), c.lines, c.digest, c.typed)

    @app.post("/api/refresh", dependencies=guard)
    def refresh() -> list[dict[str, Any]]:
        return desk.refresh()

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/{name}")
    async def static(name: str) -> FileResponse:
        if name not in ("desk.js", "desk.css"):
            raise HTTPException(404)
        return FileResponse(STATIC / name)

    return app


def main() -> None:
    configure_logging("desk")
    s = DeskSettings()  # type: ignore[call-arg]
    desk = Desk(
        TradingKite(s.kite_bin),
        Gateway(f"http://127.0.0.1:{s.port}", s.desk_key),
        Journal(s.desk_journal),
        Limits(s.desk_max_order_inr, s.desk_max_day_inr, s.desk_max_sell_order_inr, s.desk_max_sell_day_inr),
        live=s.desk_live,
        ddpi=s.desk_has_ddpi,
    )
    token = secrets.token_urlsafe(32)
    address = f"http://127.0.0.1:{s.desk_port}/#{token}"  # the part after # never leaves the browser
    mode = "LIVE: confirmed orders are real." if s.desk_live else "Practice mode: nothing is sent."
    print(f"\n  Order desk: {address}\n  {mode}\n")
    webbrowser.open(address)
    uvicorn.run(
        create_desk(desk, token, s.desk_port), host="127.0.0.1", port=s.desk_port, log_level="warning"
    )


if __name__ == "__main__":
    main()
```


**`scout/desk/static/index.html`**

```html
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Order desk</title>
<link rel="stylesheet" href="/desk.css">
<script src="/desk.js" defer></script>
</head>
<body>
<header><h1>Order desk</h1><p id="mode"></p><button id="refresh" class="quiet">Refresh</button></header>
<main>
  <p id="message" role="alert" hidden></p>
  <section id="plans"></section>
  <section id="review" hidden></section>
  <section id="journal"></section>
</main>
</body>
</html>
```


**`scout/desk/static/desk.css`**

```css
:root { --ink: #17211f; --soft: #55645f; --line: #d5ddd9; --ground: #f4f7f5; --panel: #fff; --accent: #0b6b57;
  --live: #a32020; --warn: #8a4b00; color-scheme: light dark; }
@media (prefers-color-scheme: dark) {
  :root { --ink: #e6edea; --soft: #9db0a9; --line: #33423d; --ground: #101715; --panel: #18211e; --accent: #5cc7ae;
    --live: #e06a6a; --warn: #e2a65a; }
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
body { margin: 0; background: var(--ground); color: var(--ink); font: 16px/1.5 system-ui, sans-serif; }
header { display: flex; align-items: baseline; gap: 1rem; padding: .9rem 1.5rem; border-bottom: 1px solid var(--line); }
h1 { font-size: 1.25rem; margin: 0; }
h2 { font-size: 1.05rem; margin: 1.6rem 0 .5rem; }
#mode { flex: 1; margin: 0; color: var(--soft); }
.live #mode { color: var(--live); font-weight: 700; }
main { max-width: 62rem; margin: 0 auto; padding: .5rem 1.5rem 3rem; }
button { font: inherit; font-weight: 600; padding: .5rem .95rem; border: 1px solid var(--accent); border-radius: 5px;
  background: var(--accent); color: var(--panel); cursor: pointer; }
button.quiet { background: none; color: var(--accent); border-color: var(--line); }
.live #confirm button { background: var(--live); border-color: var(--live); }
button:disabled { opacity: .5; cursor: default; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
input { font: inherit; color: var(--ink); background: var(--panel); border: 1px solid var(--line); border-radius: 5px; padding: .45rem .6rem; }
.scroll { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-variant-numeric: tabular-nums; }
th, td { padding: .45rem .8rem .45rem 0; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
th { font-size: .85rem; color: var(--soft); }
.n { text-align: right; }
.warn { color: var(--warn); }
.bad, #message { color: var(--live); }
.soft { color: var(--soft); }
#confirm { display: flex; flex-wrap: wrap; align-items: center; gap: .7rem; margin-top: 1rem; }
```


**`scout/desk/static/desk.js`**

```javascript
"use strict";
const $ = (s) => document.querySelector(s);
const token = location.hash.slice(1) || sessionStorage.getItem("desk") || "";
if (location.hash) { sessionStorage.setItem("desk", token); history.replaceState(null, "", "/"); }

function el(tag, props = {}, ...children) { // text is set as text, never as HTML
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c != null));
  return node;
}
const rupees = (v) => (v == null ? "–" : `₹${Number(v).toLocaleString("en-IN", { maximumFractionDigits: 2 })}`);
const say = (text) => { $("#message").textContent = text || ""; $("#message").hidden = !text; };

async function api(method, path, body) {
  const r = await fetch(`/api${path}`, { method, headers: { "content-type": "application/json", "x-desk-token": token },
    body: body && JSON.stringify(body) });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : "The desk refused the request.");
  return data;
}
async function busy(button, work) {
  button.disabled = true; say("");
  try { await work(); } catch (e) { say(e.message); } finally { button.disabled = false; }
}
const KIND = {
  buy: { name: "Buy", text: "Buy for delivery on NSE, limit price, valid for one day.", most: "At most" },
  sell: { name: "Sell", text: "Sell shares that you hold, limit price, valid for one day.", most: "At least" },
  stop: { name: "Stop-loss", text: "Each stop-loss waits at Zerodha for up to a year. If the price falls to the trigger, Zerodha sends one sell order with the limit price. If the price jumps below the limit, that order may stay unfilled.", most: "Limit × shares" },
};
const table = (heads, rows) => el("div", { className: "scroll" }, el("table", {},
  el("thead", {}, el("tr", {}, ...heads.map((h) => el("th", { textContent: h })))), el("tbody", {}, ...rows)));

async function load() {
  const { live, plans, limits } = await api("GET", "/plans");
  document.body.classList.toggle("live", live);
  $("#mode").textContent = live ? "LIVE: orders you confirm are real" : "Practice mode: nothing is sent to the exchange";
  $("#plans").replaceChildren(el("h2", { textContent: "Waiting plans" }),
    plans.length ? table(["Created", "Kind", "Prices of", "Orders", "Value", ""], plans.map((p) => el("tr", {},
      el("td", { textContent: new Date(p.created_at).toLocaleString("en-IN") }), el("td", { textContent: KIND[p.kind].name }), el("td", { textContent: p.as_of }),
      el("td", { textContent: p.lines.map((l) => `${l.quantity} ${l.symbol}`).join(", ") }), el("td", { textContent: rupees(p.total) }),
      el("td", {}, el("button", { className: "quiet", textContent: "Review", onclick: (e) => busy(e.target, () => review(p.id)) })))))
      : el("p", { className: "soft", textContent: "No plan is waiting. Prepare one in Stock Scout: tick stocks in a result to buy, or open Holdings to sell or to set a stop-loss." }),
    el("p", { className: "soft", textContent: `Your limits: buy ${rupees(limits.order)} per order and ${rupees(limits.day)} a day; sell ${rupees(limits.sell_order)} per order and ${rupees(limits.sell_day)} a day.` }));
}

/** Closes the review. Nothing was sent, or it is already in the list of orders below. */
const back = () => el("button", { type: "button", className: "quiet back", textContent: "← Back to the plans",
  onclick: () => { $("#review").hidden = true; $("#review").replaceChildren(); say(""); scrollTo(0, 0); } });

async function review(id) {
  const r = await api("GET", `/plans/${id}`);
  const boxes = [], kind = KIND[r.kind], stop = r.kind === "stop";
  const rows = r.lines.map((x) => {
    const box = el("input", { type: "checkbox", checked: !x.blocked, disabled: Boolean(x.blocked || r.blocked), ariaLabel: `${kind.name} ${x.symbol}` });
    boxes.push([box, x]);
    return el("tr", {}, el("td", {}, box), el("td", { textContent: x.symbol, title: x.name }), el("td", { textContent: x.quantity }),
      ...(stop ? [el("td", { textContent: rupees(x.trigger) })] : []), el("td", { textContent: rupees(x.limit) }), el("td", { textContent: rupees(x.live) }), el("td", { textContent: rupees(x.value) }),
      el("td", { className: x.blocked ? "bad" : "warn", textContent: x.blocked || x.warning }));
  });
  const chosen = () => boxes.filter(([b]) => b.checked).map(([, x]) => x);
  const summary = el("p"), typed = el("input", { autocomplete: "off", ariaLabel: "Confirmation" }), hint = el("label");
  const go = el("button", { textContent: r.live ? "Place orders" : "Test orders" });
  const word = () => `${r.phrase} ${chosen().length}`;
  const update = () => {
    const total = chosen().reduce((s, x) => s + Number(x.value), 0);
    const fees = `Taxes and fees for the whole plan: about ${rupees(r.charges)}.`;
    summary.textContent = {
      buy: `${chosen().length} orders, at most ${rupees(total)}. Available: ${rupees(r.cash)}. ${fees} Bought today: ${rupees(r.spent_today)}.`,
      sell: `${chosen().length} orders, at least ${rupees(total)} if filled. ${fees} Sold today: ${rupees(r.spent_today)}.`,
      stop: `${chosen().length} stop-loss${chosen().length === 1 ? ". It costs nothing until it sells." : "es. They cost nothing until they sell."}`,
    }[r.kind];
    hint.textContent = `Type ${word()} to confirm`;
    go.disabled = Boolean(r.blocked) || !chosen().length || typed.value.trim().toUpperCase() !== word();
  };
  boxes.forEach(([b]) => (b.onchange = update));
  typed.oninput = update;
  hint.append(" ");
  go.onclick = () => busy(go, async () => {
    typed.disabled = true;
    const done = await api("POST", `/plans/${id}/place`, { lines: chosen().map((x) => x.line), digest: r.digest, typed: typed.value });
    $("#review").replaceChildren(back(), el("h2", { textContent: r.live ? "Sent" : "Test result" }),
      table(["Stock", "State", "Order number", ""], done.map((d) => el("tr", {}, ...[d.symbol, d.state, d.order_id ?? "–", d.message].map((t) => el("td", { textContent: t }))))));
    await load(); if (r.live) await journal();
  });
  const time = r.variety === "amo" ? "After-market orders: they go to the exchange at the next opening." : r.variety === "regular" ? "Orders go to the exchange at once." : "";
  $("#review").replaceChildren(back(), el("h2", { textContent: `Review: ${kind.name}` }),
    r.blocked ? el("p", { className: "bad", textContent: r.blocked }) : el("p", { textContent: `${kind.text} ${time}` }),
    table(["", "Stock", "Shares", ...(stop ? ["Trigger"] : []), "Limit", "Price now", kind.most, "Note"], rows), summary, el("div", { id: "confirm" }, hint, typed, go));
  $("#review").hidden = false;
  update();
}

async function journal() {
  const rows = await api("POST", "/refresh");
  $("#journal").replaceChildren(el("h2", { textContent: "Orders sent from here" }),
    rows.length ? table(["Day", "Kind", "Stock", "Shares", "Limit", "State", "Order number", ""], rows.map((o) => el("tr", {},
      ...[o.day, KIND[o.kind].name, o.symbol, o.quantity, rupees(o.limit_price), o.state, o.order_id ?? "–", o.message].map((t) => el("td", { textContent: t })))))
      : el("p", { className: "soft", textContent: "None yet." }));
}
$("#refresh").onclick = (e) => busy(e.target, async () => { await load(); await journal(); });
(async () => { try { await load(); await journal(); } catch (e) { say(e.message); } })();
```


**`scripts/desk.sh`**

```bash
#!/usr/bin/env bash
# Opens the order desk. Sign in to Kite first: kite auth login
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv/bin/python -m scout.desk.app
```


What the desk checks when you confirm, on fresh data:

| Check | If it fails |
|---|---|
| The plan is exactly what you saw | Nothing is sent. Review it again |
| The typed words fit the kind and number of orders | Nothing is sent |
| Each order and the day stay within your limits | Nothing is sent |
| The price moved by at most 5% since the plan | That order is blocked |
| Buying: there is enough cash | Nothing is sent |
| Selling: the shares are delivered, and not in another open sale | That order is blocked |
| Stop-loss: the trigger is below the price, and Kite has no other trigger that sells this share | That order is blocked |
| The plan was not used, cancelled or expired | Nothing is sent |

## 4. Selling

Open **Holdings**, enter the number of shares, and send the sale to the desk. The limit price is the price minus 0.5%, rounded up. You type `SELL` and the number of orders.

- Shares that you bought yesterday are not delivered yet. The desk does not sell them.
- If a trigger for the share waits in Kite, the desk tells you. Delete it in Kite after the sale.

### The tax of a sale

**Holdings** shows the tax if you sold a whole position now. For a part, enter the shares and press **Tax of this sale**. This only calculates; it does not make a plan.

Kite does not say when you bought, and the tax depends on it. So import your trades once:

1. In Zerodha Console, open Reports, Tradebook. Choose the segment Equity and a year, and [download the CSV](https://support.zerodha.com/category/console/reports/articles/where-can-i-see-all-the-trades-i-ve-taken-for-a-particular-period).
2. Do that for each year since your first purchase.
3. Copy the files to `data/trades/`. The loader imports them. By hand: `scripts/import.sh trades ~/Downloads/tradebook-*.csv`

| What you see | Meaning |
|---|---|
| One amount | The dates are known |
| `₹0 to ₹9,855` | They are not: the first amount is for shares held longer than 12 months, the second for the others |
| `₹146 less from 25 Jan 2027` | From that day the sale counts as long-term. It assumes the same price; a fall can cost more than the tax |

The dates are used only if the trades add up to what you hold, at the same average price. After a split or a bonus they do not, and you get both amounts. Gains that you made earlier in this financial year count, as far as the imported trades show them. Losses from earlier years are not known here. For your tax return, use Zerodha's tax P&L and a professional, not this estimate.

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


## 5. Authorising a sale: CDSL or DDPI

This step decides whether a sale goes through, so read it before you rely on a stop-loss.

Your shares lie at the depository CDSL. Zerodha may only take them out with your permission. There are two ways ([Zerodha](https://support.zerodha.com/category/trading-and-markets/trading-faqs/articles/tpin-preauthorisation)):

| | How | Valid |
|---|---|---|
| CDSL TPIN | In Kite: Holdings, Authorise. You enter a PIN and a code | [One day](https://support.zerodha.com/category/trading-and-markets/trading-faqs/general/articles/validity-of-cdsl-tpin-authorisation) |
| DDPI | A form that you give Zerodha once | Until you withdraw it |

**Without a DDPI, a stop-loss protects you only on days on which you have authorised the shares.** If the trigger fires on another day, the sale [is rejected](https://support.zerodha.com/category/trading-and-markets/kite-features/gtt/articles/why-was-my-sell-gtt-order-rejected). The desk reminds you each time. Once Zerodha has your DDPI, set `DESK_HAS_DDPI=true` in `.env`, and the reminder disappears.

## 6. Stop-losses

A stop-loss here is a "GTT" at Zerodha: a trigger that waits there, also when your computer is off. If the price falls to the trigger, Zerodha sends one sell order with your limit price.

In **Holdings**, tick the stocks and choose how far below the price the trigger lies. The proposal is three average daily ranges, between 5% and 20%, so that normal swings do not trigger it. The limit lies 2% below the trigger. You type `STOP` and the number of orders.

| What you should know | |
|---|---|
| It fires once | If the sell order is not filled, Zerodha does not try again |
| The price can jump over it | If a stock opens far below your limit, the order waits unfilled, and the loss is larger than planned |
| It lasts [up to a year](https://zerodha.com/z-connect/featured/introducing-gtt-good-till-triggered-orders) | Then you need a new one |
| It does not move | If the price rises, the trigger stays where it is. Delete it in Kite and set a new one |
| After a sale or a split it is wrong | Check your triggers in Kite after either |

## 7. Place a real order

Do this only after practice mode has worked on a trading day.

1. Set your limits in `.env`. Start small.

   ```text
   DESK_LIVE=true
   DESK_MAX_ORDER_INR=2000
   DESK_MAX_DAY_INR=5000
   DESK_MAX_SELL_ORDER_INR=2000
   DESK_MAX_SELL_DAY_INR=5000
   ```

2. Restart `scripts/desk.sh`. The top line is now red and says that orders are real.
3. Buy **one share** of a liquid stock. Compare what you see in the desk with what Kite shows.
4. When the share is delivered, set a stop-loss for it, look at it in Kite, and delete it there.
5. Sell the share.
6. Raise the limits only when all of this agreed.

Set `DESK_LIVE=false` again when you want to practise.

| Time (IST) | What happens to a buy or sell order |
|---|---|
| 09:15 to 15:30, Monday to Friday | Goes to the exchange at once |
| 16:00 to 08:58 and at weekends | After-market order: Zerodha holds it until the next opening |
| 01:00 to 05:30 and in the gaps between | The desk refuses and says so |

The desk does not know public holidays. Kite decides then, and the desk shows its answer.

## 8. What the states mean

| State | Meaning | What you do |
|---|---|---|
| submitted | Kite has the order. That is not yet a trade | Press Refresh |
| filled | Bought or sold | |
| active | The stop-loss waits at Zerodha | |
| triggered | The price reached the trigger, and Zerodha sent the sale | Look in Kite whether it was filled |
| rejected | Kite or the exchange said no. The message says why | Make a new plan if you still want it |
| cancelled | Withdrawn in Kite, or ended without being filled. Kite's order book covers one day, so press Refresh on the same day | |
| unknown | The answer was lost. The order may exist | Press Refresh. If it stays unknown, look in Kite |
| skipped | Not sent: not ticked, or an earlier order was unknown | |

**Never repeat an unknown order without looking in Kite first.** The desk never does. It sends each order once and finds it again: buy and sell orders by a mark of its own, stop-losses by share, quantity and trigger price. After an unknown one it stops and sends none of the rest.

To change or cancel an order or a stop-loss that is waiting, use Kite.

## 9. Who can do what

Only the role admin can make a plan. The agents cannot. The desk accepts only calls from this computer that carry the random key in the address it printed; the key changes at each start. Anyone who uses your computer account while the desk runs can use the desk too, so close it with Ctrl+C when you are done.

The journal is in `~/.local/share/stock-scout/orders.db`, outside Docker. It is what prevents a second sending, so do not delete it on a day on which you ordered.

## Checkpoint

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


**`tests/unit/test_desk.py`**

```python
"""The order desk with a scripted Kite. No test in this file can reach a real account."""

import dataclasses
from datetime import datetime, timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from scout.collector.kite_cli import KiteError, LoginRequired
from scout.desk.app import create_desk
from scout.desk.desk import IST, Desk, Limits, Refused
from scout.desk.journal import AlreadySent, Journal, tag_for
from scout.desk.kite_trade import Order, Owned, Stop, TradingKite, Unknown, variety_at

PLAN = "11111111-1111-1111-1111-111111111111"
EVENING = datetime(2026, 12, 24, 18, 0, tzinfo=IST)


class Kite:
    def __init__(self):
        self.sent, self.answers, self.book = [], {}, {}
        self.live = {"AAA": D("100"), "BBB": D("50")}
        self.money, self.session = D(100_000), True
        self.shares = {"AAA": Owned(10, 10), "BBB": Owned(4, 0)}
        self.gtts = []

    def last_prices(self, symbols):
        if not self.session:
            raise LoginRequired("sign in")
        return {s: p for s, p in self.live.items() if s in symbols}

    def cash(self):
        return self.money

    def tick_size(self, symbol):
        return D("0.05") if symbol in self.live else None

    def charges(self, orders):
        return D("12.3")

    def orders_by_tag(self):
        return self.book

    def owned(self):
        return self.shares

    def triggers(self):
        return self.gtts

    def place_stop(self, stop, *, live):
        return self.place(stop, live=live)

    def place(self, order, *, live):
        self.sent.append((order, live))
        answer = self.answers.get(order.symbol, f"id-{order.symbol}")
        if isinstance(answer, Exception):
            raise answer
        return answer if live else None


class Gateway:
    def __init__(self):
        self.status, self.reports, self.kind = "waiting", [], "buy"
        self.lines = [self.line(1, "AAA", 10, "100", "100.50"), self.line(2, "BBB", 4, "50", "50.25")]

    @staticmethod
    def line(n, symbol, quantity, close, limit):
        return {
            "line": n,
            "symbol": symbol,
            "name": symbol,
            "quantity": quantity,
            "last_close": close,
            "limit_price": limit,
            "tick_size": "0.05",
        }

    def plans(self):
        return [{"id": PLAN, "kind": self.kind, "lines": self.lines}] if self.status == "waiting" else []

    def claim(self, plan_id):
        if self.status != "waiting":
            raise Refused("not waiting any more")
        self.status = "claimed"

    def report(self, plan_id, line, state, order_id, message):
        self.reports.append((line, state, order_id))


@pytest.fixture
def desk(tmp_path):
    return Desk(
        Kite(),
        Gateway(),
        Journal(tmp_path / "j.db"),
        Limits(D(25_000), D(100_000)),
        live=True,
        now=lambda: EVENING,
    )


def confirm(desk, lines=(1, 2), typed=None, digest=None):
    r = desk.review(PLAN)
    return desk.place(
        PLAN, list(lines), digest or r.digest, typed or f"{'BUY' if desk.live else 'TEST'} {len(lines)}"
    )


def test_confirmed_orders_are_sent_exactly_as_shown(desk):
    done = confirm(desk)
    assert [d["state"] for d in done] == ["submitted", "submitted"]
    a, b = (o for o, _ in desk.kite.sent)
    assert a == Order("AAA", 10, D("100.5"), tag_for(PLAN, 1), "amo") and b.symbol == "BBB"
    assert desk.gateway.reports == [(1, "submitted", "id-AAA"), (2, "submitted", "id-BBB")]
    assert desk.journal.total(EVENING.date()) == D("1206")


@pytest.mark.parametrize("typed", ["", "yes", "BUY", "BUY 1", "BUY 3", "TEST 2"])
def test_nothing_is_sent_without_the_exact_words(desk, typed):
    with pytest.raises(Refused, match="type BUY 2"):
        confirm(desk, typed=typed or " ")
    assert desk.kite.sent == [] and desk.gateway.status == "waiting"


def test_practice_mode_sends_nothing_and_keeps_the_plan(desk):
    desk.live = False
    done = confirm(desk)
    assert [d["state"] for d in done] == ["tested", "tested"]
    assert all(live is False for _, live in desk.kite.sent)
    assert desk.gateway.status == "waiting" and desk.journal.recent() == []


def test_a_plan_that_changed_after_the_review_is_refused(desk):
    seen = desk.review(PLAN).digest
    desk.gateway.lines[0]["quantity"] = 1000
    with pytest.raises(Refused, match="something changed"):
        confirm(desk, digest=seen)
    assert desk.kite.sent == []


def test_a_plan_can_be_used_only_once(desk):
    confirm(desk)
    with pytest.raises(Refused, match="not waiting"):
        confirm(desk)
    desk.gateway.status = "waiting"  # even if the system in Docker lost its memory
    done = confirm(desk)
    assert [d["state"] for d in done] == ["skipped", "skipped"] and len(desk.kite.sent) == 2


def test_only_the_chosen_lines_are_sent(desk):
    confirm(desk, lines=[2])
    assert [o.symbol for o, _ in desk.kite.sent] == ["BBB"]
    assert (1, "skipped", None) in desk.gateway.reports


def test_lost_answer_stops_the_rest_and_is_settled_by_the_tag(desk):
    desk.kite.answers["AAA"] = Unknown("Kite did not answer in time")
    done = confirm(desk)
    assert [d["state"] for d in done] == ["unknown", "skipped"] and len(desk.kite.sent) == 1
    desk.kite.book = {tag_for(PLAN, 1): {"order_id": 77, "status": "COMPLETE", "status_message": None}}
    assert desk.refresh()[0]["state"] == "filled" and desk.gateway.reports[-1] == (1, "filled", "77")
    assert len(desk.kite.sent) == 1  # never sent a second time


def test_lost_order_that_never_arrived_stays_unknown(desk):
    desk.kite.answers["AAA"] = Unknown("lost")
    confirm(desk, lines=[1])
    assert desk.refresh()[0]["state"] == "unknown"


def test_a_rejected_order_does_not_stop_the_others_and_frees_its_money(desk):
    desk.kite.answers["AAA"] = KiteError("Insufficient funds")
    assert [d["state"] for d in confirm(desk)] == ["rejected", "submitted"]
    assert desk.journal.total(EVENING.date()) == D("201")


@pytest.mark.parametrize(
    ("prepare", "reason"),
    [
        (lambda d: d.kite.live.update(AAA=D("106")), "AAA"),  # moved by 6%
        (lambda d: d.kite.live.pop("AAA"), "AAA"),  # unknown to Kite
        (lambda d: d.gateway.lines[0].update(limit_price="100.52"), "AAA"),  # not a valid price step
        (lambda d: d.gateway.lines[0].update(quantity=300), "AAA"),  # ₹30,150 is above the limit per order
        (lambda d: setattr(d.kite, "money", D(100)), "only ₹100"),
        (lambda d: setattr(d, "limits", Limits(D(25_000), D(1000))), "a day"),
        (lambda d: setattr(d.kite, "session", False), "kite auth login"),
        (lambda d: setattr(d, "now", lambda: EVENING.replace(hour=2)), "at this time"),
    ],
)  # fmt: skip
def test_reasons_to_refuse(desk, prepare, reason):
    prepare(desk)
    with pytest.raises(Refused, match=reason):
        confirm(desk)
    assert desk.kite.sent == []


def test_day_limit_counts_earlier_orders(desk):
    desk.limits = Limits(D(25_000), D(1300))
    confirm(desk)
    desk.gateway = Gateway()
    desk.gateway.lines = [Gateway.line(9, "BBB", 2, "50", "50.25")]
    with pytest.raises(Refused, match="₹1,206 used"):
        confirm(desk, lines=[9])


def test_journal_refuses_the_same_line_twice_even_after_a_crash(tmp_path):
    order = Order("AAA", 1, D(100), tag_for(PLAN, 1), "regular")
    Journal(tmp_path / "j.db").begin(PLAN, 1, order, EVENING.date(), D(1000))  # and the program dies here
    again = Journal(tmp_path / "j.db")
    with pytest.raises(AlreadySent):
        again.begin(PLAN, 1, order, EVENING.date(), D(1000))
    assert again.unfinished()[0]["state"] == "sending"


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        ("2026-12-24 09:14", None), ("2026-12-24 09:15", "regular"), ("2026-12-24 15:29", "regular"), ("2026-12-24 15:30", None),
        ("2026-12-24 15:59", None), ("2026-12-24 16:00", "amo"), ("2026-12-25 00:30", "amo"), ("2026-12-25 03:00", None),
        ("2026-12-25 08:57", "amo"), ("2026-12-25 08:58", None), ("2026-12-26 12:00", "amo"),
    ],
)  # fmt: skip
def test_order_kind_by_time(when, expected):
    assert variety_at(datetime.fromisoformat(when).replace(tzinfo=IST)) == expected


@pytest.mark.parametrize(
    "change",
    [
        {"symbol": "A B"},
        {"symbol": "a"},
        {"quantity": 0},
        {"quantity": -5},
        {"limit": D(0)},
        {"variety": "co"},
        {"tag": "a-b"},
    ],
)
def test_impossible_orders_cannot_even_be_built(change):
    good = Order("AAA", 1, D(1), "ss12345678", "amo")
    with pytest.raises(ValueError):
        dataclasses.replace(good, **change)


def test_the_trading_wrapper_still_refuses_other_commands():
    kite = TradingKite("/nonexistent")
    for command in [
        ("orders", "cancel"),
        ("gtt", "place"),
        ("request", "post"),
        ("portfolio", "convert"),
        ("orders", "place"),
    ]:
        with pytest.raises(PermissionError):
            kite._run(command)


# ---------- the page of the desk ----------
def client(desk, host="127.0.0.1:8090", token="t" * 43):
    return TestClient(
        create_desk(desk, "t" * 43, 8090), base_url=f"http://{host}", headers={"x-desk-token": token}
    )


def test_page_needs_the_token_and_the_right_address(desk):
    assert client(desk).get("/api/plans").status_code == 200
    assert client(desk, token="wrong").get("/api/plans").status_code == 401
    assert client(desk, token="").post(f"/api/plans/{PLAN}/place", json={}).status_code == 401
    assert client(desk, host="evil.example:8090").get("/api/plans").status_code == 421
    assert client(desk).get("/desk.py").status_code == 404


def test_review_and_confirmation_over_http(desk):
    c = client(desk)
    r = c.get(f"/api/plans/{PLAN}").json()
    assert r["phrase"] == "BUY" and r["variety"] == "amo" and D(r["lines"][0]["value"]) == D("1005")
    body = {"lines": [1, 2], "digest": r["digest"], "typed": "buy 2"}
    assert [d["state"] for d in c.post(f"/api/plans/{PLAN}/place", json=body).json()] == [
        "submitted",
        "submitted",
    ]
    assert c.post(f"/api/plans/{PLAN}/place", json=body).status_code == 409
    assert len(c.post("/api/refresh").json()) == 2


def test_overnight_orders_count_for_the_day_they_were_sent(desk):
    confirm(desk)
    assert desk.journal.total(EVENING.date() + timedelta(days=1)) == 0


# ---------- selling ----------
@pytest.fixture
def selling(desk):
    desk.gateway.kind = "sell"
    desk.gateway.lines = [
        desk.gateway.line(1, "AAA", 10, "100", "99.50"),
        desk.gateway.line(2, "BBB", 4, "50", "49.75"),
    ]
    return desk


def test_a_sale_is_sent_as_a_sale_and_counted_separately(selling):
    done = confirm(selling, typed="SELL 2")
    assert [d["state"] for d in done] == ["submitted", "submitted"]
    assert selling.kite.sent[0][0] == Order("AAA", 10, D("99.5"), tag_for(PLAN, 1), "amo", "SELL")
    day = EVENING.date()
    assert selling.journal.total(day, "sell") == D("1194") and selling.journal.total(day) == 0


@pytest.mark.parametrize("typed", ["BUY 2", "STOP 2", "SELL 1"])
def test_the_words_of_another_kind_do_not_confirm_a_sale(selling, typed):
    with pytest.raises(Refused, match="type SELL 2"):
        confirm(selling, typed=typed)
    assert selling.kite.sent == []


def test_more_than_you_hold_cannot_be_sold(selling):
    selling.kite.shares["AAA"] = Owned(9, 9)
    assert "only 9 delivered" in selling.review(PLAN).lines[0].blocked
    selling.kite.shares.pop("BBB")
    assert "only 0" in selling.review(PLAN).lines[1].blocked


def test_shares_in_an_open_sale_cannot_be_sold_again(selling):
    selling.kite.shares["AAA"] = Owned(15, 15)
    other = Order("AAA", 6, D(99), "ss00000000", "amo", "SELL")
    selling.journal.begin("other", 1, other, EVENING.date(), D(10_000), "sell")
    assert "only 9 delivered" in selling.review(PLAN).lines[0].blocked


def test_the_missing_authorisation_is_mentioned(selling):
    a, b = selling.review(PLAN).lines
    assert a.warning == "" and "CDSL" in b.warning  # AAA is authorised, BBB is not
    selling.ddpi = True
    assert selling.review(PLAN).lines[1].warning == ""


def test_sales_have_their_own_limits(selling):
    selling.limits = Limits(D(1), D(1), D(995), D(1000))
    assert not selling.review(PLAN).lines[0].blocked
    with pytest.raises(Refused, match="1,000 a day"):
        confirm(selling, typed="SELL 2")


# ---------- stop-loss ----------
@pytest.fixture
def stopping(desk):
    desk.gateway.kind = "stop"
    desk.gateway.lines = [desk.gateway.line(1, "AAA", 10, "100", "88.20") | {"trigger_price": "90"}]
    return desk


def test_a_stop_loss_is_set_and_followed(stopping):
    stopping.kite.answers["AAA"] = "77"
    (done,) = confirm(stopping, lines=(1,), typed="STOP 1")
    assert done["state"] == "active"
    assert stopping.kite.sent == [(Stop("AAA", 10, D("90"), D("88.2"), D(100), tag_for(PLAN, 1)), True)]
    gtt = {"id": "77", "symbol": "AAA", "quantity": 10, "trigger": D(90), "status": "triggered"}
    stopping.kite.gtts = [gtt | {"problem": "no holdings"}]
    (entry,) = stopping.refresh()
    assert entry["state"] == "triggered" and "no holdings" in entry["message"]
    assert stopping.refresh()[0]["state"] == "triggered"


def test_a_lost_stop_loss_is_found_by_share_quantity_and_trigger(stopping):
    stopping.kite.answers["AAA"] = Unknown("lost")
    (done,) = confirm(stopping, lines=(1,), typed="STOP 1")
    assert done["state"] == "unknown"
    base = {"symbol": "AAA", "quantity": 10, "trigger": D(90), "status": "active", "problem": ""}
    stopping.kite.gtts = [base | {"id": "5", "trigger": D(80)}, base | {"id": "6"}]
    (entry,) = stopping.refresh()
    assert (entry["state"], entry["order_id"]) == ("active", "6") and len(stopping.kite.sent) == 1


def test_a_second_stop_loss_for_a_share_is_refused(stopping):
    stopping.kite.gtts = [
        {"id": "9", "symbol": "AAA", "quantity": 10, "trigger": D(85), "status": "active", "problem": ""}
    ]
    assert "number 9" in stopping.review(PLAN).lines[0].blocked
    stopping.gateway.kind = "sell"
    assert "Delete it after the sale" in stopping.review(PLAN).lines[0].warning


@pytest.mark.parametrize("now", ["90", "89", "90.3"])
def test_a_trigger_must_lie_below_the_price(stopping, now):
    stopping.kite.live["AAA"] = D(now)
    stopping.gateway.lines[0]["last_close"] = now
    assert "too close" in stopping.review(PLAN).lines[0].blocked


def test_a_stop_loss_always_mentions_the_authorisation_without_ddpi(stopping):
    assert "CDSL" in stopping.review(PLAN).lines[0].warning


@pytest.mark.parametrize(
    "change",
    [{"trigger": D(101)}, {"limit": D(90)}, {"limit": D(95)}, {"quantity": 0}, {"symbol": "--confirm"}],
)
def test_impossible_stop_losses_cannot_be_built(change):
    good = Stop("AAA", 1, D(90), D(88), D(100), "ss00000000")
    with pytest.raises(ValueError):
        dataclasses.replace(good, **change)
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


**`tests/contract/test_kite_orders.py`**

```python
"""Does the installed `kite` send an order exactly as it was confirmed? The orders go to the imitation."""

import json
from decimal import Decimal

import pytest

from scout.collector.kite_cli import KiteError, LoginRequired
from scout.desk import kite_trade
from scout.desk.kite_trade import Order, Owned, Stop, TradingKite, Unknown
from tests.contract.imitation import BINARY, NEEDS_KITE, Api

pytestmark = NEEDS_KITE
BUY = Order("INFY", 3, Decimal("1080.5"), "ss0123456789abcdef", "regular")


@pytest.fixture
def trading(kite):
    return TradingKite(BINARY)


def test_dry_run_sends_nothing(trading):
    assert trading.place(BUY, live=False) is None
    assert Api.orders == [] and Api.seen == []


def test_live_order_reaches_kite_with_exactly_these_fields(trading):
    assert trading.place(BUY, live=True) == "151220000000000"
    assert Api.orders == [{
        "path": "/orders/regular", "exchange": "NSE", "tradingsymbol": "INFY", "transaction_type": "BUY", "order_type": "LIMIT",
        "quantity": "3", "product": "CNC", "price": "1080.5", "validity": "DAY", "tag": "ss0123456789abcdef",
    }]  # fmt: skip


def test_after_market_order_uses_its_own_address(trading):
    trading.place(Order("M&M", 1, Decimal(3000), "ss0123456789abcdef", "amo"), live=True)
    assert Api.orders[0]["path"] == "/orders/amo" and Api.orders[0]["tradingsymbol"] == "M&M"


def test_rejection_is_final_and_a_server_error_is_unknown(trading):
    Api.status, Api.error = 400, "InputException"
    with pytest.raises(KiteError) as exc:
        trading.place(BUY, live=True)
    assert not isinstance(exc.value, Unknown)
    Api.status, Api.error = 503, "NetworkException"
    with pytest.raises(Unknown):
        trading.place(BUY, live=True)
    assert len(Api.orders) == 2  # one request each: orders are never repeated


def test_timeout_is_unknown_and_not_repeated(trading, monkeypatch):
    real = kite_trade.subprocess.run
    monkeypatch.setattr(kite_trade.subprocess, "run", lambda *a, **kw: real(*a, **(kw | {"timeout": 1})))
    Api.hang = 2
    with pytest.raises(Unknown, match="in time"):
        trading.place(BUY, live=True)
    assert len(Api.orders) == 1


def test_no_session(trading, monkeypatch):
    monkeypatch.delenv("KITE_ACCESS_TOKEN")
    with pytest.raises(LoginRequired):
        trading.place(BUY, live=True)


def test_figures_for_the_review(trading, tmp_path):
    row = {"instrument_token": 408065, "tradingsymbol": "INFY", "name": "INFOSYS", "exchange": "NSE", "expiry": None,
           "strike": None, "tick_size": 0.1, "lot_size": 1, "instrument_type": "EQ", "segment": "NSE"}  # fmt: skip
    (tmp_path / "kite").mkdir()
    (tmp_path / "kite" / "instruments.json").write_text(json.dumps([row]))
    assert trading.last_prices(["INFY"]) == {"INFY": Decimal("1074.35")}
    assert trading.cash() == Decimal("99725.05")
    assert trading.tick_size("INFY") == Decimal("0.1") and trading.tick_size("DEMO01") is None
    assert trading.charges([BUY]) == Decimal("1.5")
    assert trading.orders_by_tag()["ss0123456789abcdef"]["status"] == "COMPLETE"


def test_a_sale_differs_only_in_its_direction(trading):
    trading.place(Order("INFY", 3, Decimal("1080.5"), "ss0123456789abcdef", "regular", "SELL"), live=True)
    assert Api.orders[0]["transaction_type"] == "SELL" and Api.orders[0]["order_type"] == "LIMIT"


STOP = Stop("INFY", 3, Decimal("970.5"), Decimal("951"), Decimal("1075"), "ss0123456789abcdef")


def test_a_stop_loss_reaches_kite_with_exactly_these_fields(trading):
    assert trading.place_stop(STOP, live=False) is None and Api.orders == []
    assert trading.place_stop(STOP, live=True) == "123"
    (sent,) = Api.orders
    assert sent["path"] == "/gtt/triggers" and sent["type"] == "single"
    assert json.loads(sent["condition"]) == {
        "exchange": "NSE", "tradingsymbol": "INFY", "trigger_values": [970.5], "last_price": 1075.0,
    }  # fmt: skip
    assert json.loads(sent["orders"]) == [{
        "exchange": "NSE", "tradingsymbol": "INFY", "transaction_type": "SELL", "quantity": 3, "order_type": "LIMIT",
        "product": "CNC", "price": 951.0,
    }]  # fmt: skip


def test_a_lost_stop_loss_is_unknown(trading):
    Api.status, Api.error = 503, "NetworkException"
    with pytest.raises(Unknown):
        trading.place_stop(STOP, live=True)
    assert len(Api.orders) == 1


def test_holdings_and_triggers_are_read_correctly(trading):
    assert trading.owned() == {"AARON": Owned(1, 1)}  # not the 1,000 shares bought with borrowed money
    assert trading.triggers() == [
        {
            "id": "105099",
            "symbol": "RAIN",
            "status": "triggered",
            "trigger": Decimal("93.7"),
            "quantity": 7,
            "problem": "Not authorised",
        }
    ]
```


```bash
.venv/bin/python -m pytest -q tests/unit/test_allocation.py tests/unit/test_desk.py tests/contract
```

The contract tests place orders with the real `kite` program, at an imitation of Zerodha's server on your own computer. They need no login. Run them after each `kite upgrade`, since the program is new and still changing.
