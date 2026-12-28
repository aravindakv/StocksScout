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
    ChartRange,
    HeadlineLabel,
    Holding,
    Instrument,
    MinuteBatch,
    NewsItem,
    Quote,
    StockClass,
    Symbol,
    Trade,
)
from scout.common.db import make_pool, ping
from scout.common.plugins import PluginHost, watch
from scout.common.service import create_app, require_internal
from scout.marketdata import charts, today
from scout.marketdata import repository as repo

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


@api.put("/classes")
async def put_classes(items: list[StockClass]) -> dict[str, int]:
    return {"stored": await repo.classify(pool, items)}


@api.get("/sync-state")
async def get_sync_state() -> list[dict[str, Any]]:
    return await repo.sync_state(pool)


@api.put("/candles")
async def put_candles(batch: CandleBatch) -> dict[str, Any]:
    try:
        return await repo.ingest(pool, batch, plugins.current.scripts)
    except ForeignKeyViolation:
        raise HTTPException(404, f"{batch.symbol} is not in the universe") from None


@api.put("/minutes")
async def put_minutes(batch: MinuteBatch) -> dict[str, int]:
    try:
        return {"stored": await charts.put_minutes(pool, batch)}
    except ForeignKeyViolation:
        raise HTTPException(404, f"{batch.symbol} is not in the universe") from None


@api.get("/chart/{symbol}")
async def get_chart(symbol: Symbol, span: ChartRange = Query(default="1y", alias="range")) -> dict[str, Any]:
    if (found := await charts.chart(pool, symbol, span)) is None:
        raise HTTPException(404, f"{symbol} is not in your stock list")
    return found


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


@api.put("/trades")
async def put_trades(items: list[Trade]) -> dict[str, int]:
    return {"new": await repo.put_trades(pool, items)}


@api.get("/trades")
async def get_trades() -> list[dict[str, Any]]:
    return await repo.trades(pool)


# ---------- live prices, company accounts, news ----------
@api.put("/quotes")
async def put_quotes(items: list[Quote]) -> dict[str, int]:
    await charts.add_live(pool, items)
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
