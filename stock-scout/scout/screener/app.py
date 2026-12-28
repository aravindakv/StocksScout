"""Screener service: strategies, custom criteria, backtests. It keeps no market data of its own."""

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import pathlib
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Any

import pandas as pd
import structlog
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from prometheus_client import Gauge

from scout.common import rules
from scout.common.config import CommonSettings
from scout.common.contracts import (
    AdviceRequest,
    BacktestRequest,
    ChosenStocks,
    CustomStrategy,
    ScreenRequest,
    ScreenResult,
    Selectable,
    StockTestRequest,
)
from scout.common.db import make_pool, ping
from scout.common.extra_fields import TODAY_FIELDS
from scout.common.plugins import PluginHost, watch
from scout.common.resilience import CircuitOpenError, ResilientClient, UpstreamError
from scout.common.service import create_app, require_internal
from scout.screener import advice, today
from scout.screener.backtest import backtest
from scout.screener.engine import MIN_HISTORY, UNKNOWN, Part, Recipe, fields_used, frame_from, run
from scout.screener.engine import settings as strategy_settings
from scout.screener.stock_test import stock_test
from scout_sdk import Strategy

log = structlog.get_logger()
settings = CommonSettings()  # type: ignore[call-arg]
pool = make_pool(settings.database_url, max_size=4)
plugins = PluginHost(settings.plugins_dir)
PRICES_AS_OF = Gauge("market_data_as_of_seconds", "Date of the newest prices, as a Unix time")
market = ResilientClient("marketdata", settings.marketdata_url, settings.internal_token, timeout=20)
CACHE_SECONDS = 60
TODAY_SECONDS = 10  # live prices and accounts
HISTORY_SECONDS = 600
KEEP_RUNS_DAYS = 365


class Snapshot:
    """The latest features, cached for a minute. If market data is down, the last copy is still
    served and marked stale: yesterday's prices are more useful than an error, if they say so."""

    def __init__(self) -> None:
        self.frame: pd.DataFrame | None = None
        self.as_of: date | None = None
        self.loaded = 0.0
        self.today: dict[str, Any] = {"quotes": [], "accounts": []}
        self.today_loaded = float("-inf")
        self.lock = asyncio.Lock()

    async def get(self) -> tuple[pd.DataFrame, date, bool]:
        async with self.lock:  # one refresh at a time, however many requests are waiting
            stale = False
            if self.frame is None or time.monotonic() - self.loaded > CACHE_SECONDS:
                try:
                    body = await market.request("GET", "/v1/features")
                except (UpstreamError, CircuitOpenError):
                    if self.frame is None:
                        raise
                    stale = True
                    log.warning("serving_stale_features", as_of=str(self.as_of))
                else:
                    if body["as_of"] is None:
                        raise HTTPException(
                            409,
                            "no market data yet. The loader brings it (scripts/loader.sh status), or run scripts/sync.sh",
                        )
                    self.frame, self.as_of = (
                        frame_from(body["rows"], plugins.current.fields),
                        date.fromisoformat(body["as_of"]),
                    )
                    PRICES_AS_OF.set(datetime.combine(self.as_of, datetime.min.time(), UTC).timestamp())
                    self.loaded = time.monotonic()
            if time.monotonic() - self.today_loaded > TODAY_SECONDS:
                try:
                    self.today = await market.request("GET", "/v1/today")
                except (UpstreamError, CircuitOpenError):
                    # An old price must not look like a live one. Accounts change slowly and may stay.
                    self.today = {"quotes": [], "accounts": self.today["accounts"]}
                self.today_loaded = time.monotonic()
            assert self.frame is not None and self.as_of is not None
            return today.join(self.frame, self.today), self.as_of, stale

    def expire(self) -> None:
        self.loaded = float("-inf")


snapshot = Snapshot()


async def forget_old_runs() -> None:
    """Once a day. Every replica does it; deleting twice does no harm."""
    while True:
        with contextlib.suppress(Exception):
            async with pool.connection() as conn:
                await conn.execute(
                    "delete from runs where created_at < now() - make_interval(days => %s)", (KEEP_RUNS_DAYS,)
                )
        await asyncio.sleep(86_400)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await pool.open()
    await asyncio.to_thread(plugins.refresh)  # before the service reports that it is ready
    tasks = [
        asyncio.create_task(watch(plugins, settings.plugins_check_seconds, after=snapshot.expire)),
        asyncio.create_task(forget_old_runs()),
    ]
    yield
    for task in tasks:
        task.cancel()
    await market.aclose()
    await pool.close()


app = create_app("screener", lifespan=lifespan, ready=lambda: ping(pool), log_level=settings.log_level)
api = APIRouter(prefix="/v1", dependencies=[Depends(require_internal(settings.internal_token))])


@app.exception_handler(rules.RuleError)
async def bad_rule(_: Request, exc: rules.RuleError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=422)


def version_of(definition: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()[:12]


async def saved_definitions(ids: list[str]) -> dict[str, dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute("select id, definition from custom_strategies where id = any(%s)", (ids,))
        return {r["id"]: r["definition"] for r in await cur.fetchall()}


async def resolve(req: Selectable) -> Recipe:
    """Turns IDs into strategies. A saved combination stands for the strategies it consists of."""
    catalogue = plugins.current.strategies  # one picture for the whole request
    asked = [req, *req.more]
    stored = await saved_definitions([p.strategy_id for p in asked if p.strategy_id not in catalogue])
    parts: list[Part] = []
    extra, need, saved_id, name = list(req.extra_rules), req.need, "", ""
    for i, p in enumerate(asked):
        if s := catalogue.get(p.strategy_id):
            parts.append(Part(s, p.params, p.weight))
            continue
        if p.strategy_id not in stored:
            raise HTTPException(404, f"no strategy with id {p.strategy_id}")
        c = CustomStrategy(**stored[p.strategy_id])
        if not c.parts:
            parts.append(
                Part(
                    rules.as_strategy(p.strategy_id, c, version_of(stored[p.strategy_id])), p.params, p.weight
                )
            )
            continue
        if i or p.params:
            raise rules.RuleError(f"“{c.name}” is a combination. Use it alone or first, without settings.")
        for q in c.parts:
            if q.strategy_id not in catalogue:
                raise HTTPException(404, f"“{c.name}” uses {q.strategy_id}, which no longer exists")
            parts.append(Part(catalogue[q.strategy_id], q.params, q.weight))
        extra, need = [*c.rules, *extra], need or c.need
        if not req.more:
            saved_id, name = p.strategy_id, c.name
    return Recipe(
        tuple(parts),
        tuple(extra),
        need or 1,
        tuple(req.sectors),
        tuple(req.sizes),
        req.per_sector,
        saved_id,
        name,
    )


@api.get("/strategies")
async def list_strategies() -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute("select id, definition from custom_strategies order by name")
        stored = [(r["id"], CustomStrategy(**r["definition"])) for r in await cur.fetchall()]
    catalogue = plugins.current.strategies
    listed: list[tuple[Strategy, bool, list[str]]] = [(s, False, []) for s in catalogue.values()]
    for id, c in stored:
        names = [
            catalogue[p.strategy_id].name if p.strategy_id in catalogue else p.strategy_id for p in c.parts
        ]
        listed.append((rules.as_strategy(id, c, ""), True, names))
    return [
        {
            "id": s.id, "name": s.name, "custom": custom, "parts": names, "version": s.version,
            "idea": s.idea or (f"Combines {', '.join(names)}." if names else ""),
            "risk": s.risk, "keywords": s.keywords, "rank_by": s.rank_by, "descending": s.descending,
            "params": s.params.model_json_schema().get("properties", {}),
        }
        for s, custom, names in listed
    ]  # fmt: skip


@api.get("/fields")
async def fields() -> dict[str, str]:
    return plugins.current.fields | TODAY_FIELDS


@api.get("/classes")
async def classes() -> dict[str, dict[str, int]]:
    """The sectors and sizes that your stocks have, with the number of stocks in each."""
    frame, _, _ = await snapshot.get()
    counts = {c: frame[c].replace("", UNKNOWN).value_counts().sort_index() for c in ("sector", "size")}
    return {c: {str(k): int(v) for k, v in n.items()} if frame[c].any() else {} for c, n in counts.items()}


@api.get("/plugins")
async def plugin_status() -> list[dict[str, Any]]:
    return [dataclasses.asdict(s) for s in plugins.current.status]


@api.post("/screens")
async def screen(req: ScreenRequest) -> ScreenResult:
    recipe = await resolve(req)
    frame, as_of, stale = await snapshot.get()
    result = await asyncio.to_thread(run, recipe, frame, req, as_of=as_of, stale=stale)
    async with pool.connection() as conn:
        await conn.execute(
            """insert into runs (id, strategy_id, strategy_version, request, as_of, matched, symbols)
               values (%s, %s, %s, %s, %s, %s, %s)""",
            (
                result.run_id,
                recipe.key,
                recipe.version,
                req.model_dump_json(),
                as_of,
                result.matched,
                [r.symbol for r in result.rows],
            ),
        )
    return result


@api.post("/custom-strategies", status_code=201)
async def save_custom(c: CustomStrategy) -> dict[str, str]:
    known = plugins.current.fields | TODAY_FIELDS
    rules.check(c.rules, known)
    if c.rank_by not in known:
        raise rules.RuleError(f"unknown field: {c.rank_by}")
    for p in c.parts:
        if (s := plugins.current.strategies.get(p.strategy_id)) is None:
            raise rules.RuleError(
                f"{p.strategy_id} cannot be part of a combination: it is not a strategy file"
            )
        strategy_settings(s, p.params)  # refuses wrong settings now, not at the first use
    slug = re.sub(r"[^a-z0-9]+", "_", c.name.lower()).strip("_") or uuid.uuid4().hex[:8]
    async with pool.connection() as conn:
        cur = await conn.execute(
            """insert into custom_strategies (id, name, definition) values (%s, %s, %s)
               on conflict (id) do nothing returning id""",
            (f"custom_{slug}", c.name, json.dumps(c.model_dump(exclude_none=True))),
        )
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(409, "a strategy with this name exists already")
    return {"id": row["id"]}


@api.delete("/custom-strategies/{strategy_id}")
async def delete_custom(strategy_id: str) -> dict[str, int]:
    async with pool.connection() as conn:
        cur = await conn.execute("delete from custom_strategies where id = %s", (strategy_id,))
    if cur.rowcount == 0:
        raise HTTPException(404, "no such custom strategy")
    return {"deleted": cur.rowcount}


async def testable(req: Selectable) -> Recipe:
    if req.sizes:
        raise rules.RuleError(
            "the size of a company is known for today only. Today's large companies are those that did well, so a "
            "test on them would be looking into the future. Clear the choice of size for the backtest"
        )
    recipe = await resolve(req)
    if of_today := sorted(fields_used(recipe) & TODAY_FIELDS.keys()):
        raise rules.RuleError(
            f"{', '.join(of_today)} cannot be tested on the past: only today's value is known, and using it "
            "for earlier years would be looking into the future"
        )
    return recipe


@api.post("/backtests")
async def run_backtest(req: BacktestRequest) -> dict[str, Any]:
    recipe = await testable(req)
    return await asyncio.to_thread(backtest, recipe, await history.get(), req)


@api.post("/backtests/stocks")
async def run_stock_test(req: StockTestRequest) -> dict[str, Any]:
    recipe = await testable(req)
    return await asyncio.to_thread(stock_test, recipe, await history.get(), req)


class History:
    """What was known at the end of each month. Kept for some minutes, because people try a strategy on
    one stock after another, and loading five years takes longer than testing them."""

    def __init__(self) -> None:
        self.frames: list[tuple[date, pd.DataFrame]] = []
        self.loaded, self.fields = float("-inf"), set[str]()
        self.lock = asyncio.Lock()

    async def get(self) -> list[tuple[date, pd.DataFrame]]:
        async with self.lock:
            fields = plugins.current.fields
            if time.monotonic() - self.loaded > HISTORY_SECONDS or self.fields != set(fields):
                frames = []
                for day in await market.request("GET", "/v1/features/month-ends"):
                    body = await market.request("GET", "/v1/features", params={"as_of": day})
                    frames.append((date.fromisoformat(day), frame_from(body["rows"], fields)))
                if len(frames) < 3:  # not kept, so that a sync counts at once
                    raise HTTPException(409, "not enough history for a backtest")
                self.frames, self.loaded, self.fields = frames, time.monotonic(), set(fields)
            return self.frames


history = History()


# ---------- suggestions ----------
def policy() -> advice.Policy:
    """Read for each request, so a change in the file counts at once."""
    return advice.load(
        pathlib.Path(settings.plugins_dir) / "advice.yaml", {*plugins.current.fields, *TODAY_FIELDS}
    )


@api.post("/advice")
async def suggestions(req: AdviceRequest) -> dict[str, Any]:
    p = policy()
    frame, as_of, stale = await snapshot.get()
    holdings = await market.request("GET", "/v1/holdings")
    if req.scope == "holdings":
        wanted = [h["symbol"] for h in holdings if h["symbol"] in frame.index]
    elif req.scope == "symbols":
        wanted = [s for s in dict.fromkeys(req.symbols) if s in frame.index]
    else:
        ok = frame[
            (frame["turnover_cr_20d"] >= req.min_turnover_cr) & (frame["history_sessions"] >= MIN_HISTORY)
        ]
        points = advice.score(p.checks, advice.votes(p.checks, ok)).sort_index()
        wanted = list(points.sort_values(ascending=False, kind="stable").index[: req.limit])
    news = await market.request("GET", "/v1/news", params={"symbol": wanted[:50]}) if wanted else []
    rows = advice.suggest(p, frame.loc[wanted], holdings, news, frame["sector"].to_dict())
    return {"as_of": as_of, "stale": stale, "rows": rows, "notes": advice.remarks(rows)}


@api.post("/advice/backtest")
async def test_the_rules() -> dict[str, Any]:
    req = BacktestRequest(strategy_id="advice")
    return await asyncio.to_thread(
        backtest, Recipe((Part(advice.as_strategy(policy()), {}),)), await history.get(), req
    )


@api.post("/advice/backtest/stocks")
async def test_the_rules_on_stocks(req: ChosenStocks) -> dict[str, Any]:
    recipe = Recipe((Part(advice.as_strategy(policy()), {}),))
    test = StockTestRequest(strategy_id="advice", symbols=req.symbols)
    return await asyncio.to_thread(stock_test, recipe, await history.get(), test)


app.include_router(api)
