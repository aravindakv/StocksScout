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
