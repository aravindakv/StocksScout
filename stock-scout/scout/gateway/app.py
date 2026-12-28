"""API gateway: the only service that the outside can reach. It signs people in, limits the request
rate, and forwards a fixed list of routes. A route that is not written here does not exist."""

import asyncio
import hmac
import pathlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any
from urllib.parse import quote
from uuid import UUID

from fastapi import (
    APIRouter,
    Body,
    Cookie,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError

from scout.common.config import CommonSettings
from scout.common.contracts import (
    Accounts,
    AdviceRequest,
    AllocationRequest,
    BacktestRequest,
    CandleBatch,
    ChartRange,
    ChosenStocks,
    ClaudeReply,
    CustomStrategy,
    ExplainRequest,
    Holding,
    IdempotencyKey,
    Instrument,
    LineReport,
    LoaderReport,
    MinuteBatch,
    NewsItem,
    PlanDraft,
    PlanRequest,
    Quote,
    ResearchJob,
    ResearchRequest,
    ScreenRequest,
    StockClass,
    StockTestRequest,
    Symbol,
    TaxRequest,
    Trade,
)
from scout.common.db import make_pool, ping
from scout.common.resilience import ResilientClient
from scout.common.service import create_app
from scout.gateway.permissions import ROLES, Permission
from scout.gateway.security import allow, hash_password, issue_token, read_token, verify_password
from scout.gateway.users import User, Users

STATIC = pathlib.Path(__file__).parent / "static"


class GatewaySettings(CommonSettings):
    scout_user: str = "admin"
    scout_password_hash: str
    session_secret: str = Field(min_length=32)
    session_minutes: int = 60
    user_requests_per_minute: int = 120
    login_attempts_per_minute: int = 5
    ingest_key: str = Field(min_length=24)
    desk_key: str = Field(min_length=24)
    bridge_key: str = Field(min_length=24)
    llm_provider: str = "stub"
    cookie_secure: bool = False  # set to true as soon as the site is served over HTTPS


settings = GatewaySettings()  # type: ignore[call-arg]
pool = make_pool(settings.database_url, max_size=3)
users = Users(pool)
NOBODY = hash_password("nobody")  # checked when a name does not exist, so that both cases take equally long
redis = Redis.from_url(settings.redis_url, decode_responses=True)
market = ResilientClient("marketdata", settings.marketdata_url, settings.internal_token, timeout=30)
screener = ResilientClient("screener", settings.screener_url, settings.internal_token, timeout=30)
# Backtests are slow, so they get their own client. A slow backtest cannot open the breaker of screens.
backtests = ResilientClient("screener-backtest", settings.screener_url, settings.internal_token, timeout=120)
orders = ResilientClient("orders", settings.orders_url, settings.internal_token, timeout=30)
agents = ResilientClient("agents", settings.agents_url, settings.internal_token, timeout=10)
# scripts/claude.sh waits up to 20 seconds for a question, so it needs more time than people do.
claude = ResilientClient("agents-claude", settings.agents_url, settings.internal_token, timeout=40)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await pool.open()
    await users.ensure_first_admin(settings.scout_user, settings.scout_password_hash)
    yield
    for client in (market, screener, backtests, agents, claude, orders):
        await client.aclose()
    await redis.aclose()
    await pool.close()


app = create_app("gateway", lifespan=lifespan, ready=lambda: ping(pool), log_level=settings.log_level)


@app.middleware("http")
async def security_headers(request: Request, call_next: Any) -> Response:
    response: Response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# ---------------- who is calling, and what may they do ----------------
async def signed_in(
    request: Request,
    session: Annotated[str, Cookie()] = "",
    x_requested_with: Annotated[str, Header()] = "",
) -> User:
    name = read_token(session, settings.session_secret)
    user = await users.get(name) if name else None
    if user is None:
        raise HTTPException(401, "please sign in")
    # Another site can make a browser send a form, but not this header.
    if request.method not in ("GET", "HEAD") and x_requested_with != "stock-scout":
        raise HTTPException(403, "missing request header")
    if not await allow(redis, f"user:{user.username}", settings.user_requests_per_minute, 60, if_down=True):
        raise HTTPException(429, "too many requests, wait a minute", {"Retry-After": "60"})
    return user


Person = Annotated[User, Depends(signed_in)]


def needs(permission: Permission) -> Any:
    """Route dependency. Every route for people names the permission it needs; a test enforces it."""

    async def check(user: Person) -> None:
        if permission not in ROLES[user.role]:
            raise HTTPException(403, f"your role ({user.role}) does not allow this")

    check.permission = permission  # type: ignore[attr-defined]
    return Depends(check)


async def collector(authorization: Annotated[str, Header()] = "") -> None:
    if not hmac.compare_digest(authorization.encode(), f"Bearer {settings.ingest_key}".encode()):
        raise HTTPException(401, "wrong ingest key")


async def order_desk(authorization: Annotated[str, Header()] = "") -> None:
    if not hmac.compare_digest(authorization.encode(), f"Bearer {settings.desk_key}".encode()):
        raise HTTPException(401, "wrong desk key")


async def claude_program(authorization: Annotated[str, Header()] = "") -> None:
    if not hmac.compare_digest(authorization.encode(), f"Bearer {settings.bridge_key}".encode()):
        raise HTTPException(401, "wrong bridge key")


class Login(BaseModel):
    username: str = Field(max_length=80)
    password: str = Field(max_length=200)


def client_ip(request: Request) -> str:
    """The last entry is the one that our own load balancer added; earlier ones can be forged."""
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[-1].strip() or (request.client.host if request.client else "unknown")


@app.post("/api/login")
async def login(body: Login, request: Request, response: Response) -> dict[str, str]:
    if not await allow(
        redis, f"login:{client_ip(request)}", settings.login_attempts_per_minute, 60, if_down=False
    ):
        raise HTTPException(429, "too many attempts, wait a minute", {"Retry-After": "60"})
    user = await users.get(body.username, fresh=True)
    if not verify_password(body.password, user.password_hash if user else NOBODY) or user is None:
        raise HTTPException(401, "wrong name or password")
    response.set_cookie(
        "session",
        issue_token(user.username, settings.session_secret, settings.session_minutes),
        max_age=settings.session_minutes * 60,
        httponly=True,
        samesite="strict",
        secure=settings.cookie_secure,
    )
    return {"user": user.username}


@app.post("/api/logout")
async def logout(response: Response) -> dict[str, str]:
    response.delete_cookie("session")
    return {"status": "signed out"}


# ---------------- routes for people ----------------
api = APIRouter(prefix="/api")
P = Permission


@api.get("/me")
async def me(user: Person) -> dict[str, Any]:
    """The page hides what a role may not do. The protection is the check on each route."""
    return {
        "user": user.username,
        "role": user.role,
        "permissions": sorted(ROLES[user.role]),
        "language_model": settings.llm_provider != "stub",
    }


@api.get("/strategies", dependencies=[needs(P.SCREENS_RUN)])
async def strategies() -> Any:
    return await screener.request("GET", "/v1/strategies")


@api.get("/fields", dependencies=[needs(P.SCREENS_RUN)])
async def fields() -> Any:
    return await screener.request("GET", "/v1/fields")


@api.get("/loader", dependencies=[needs(P.SCREENS_RUN)])
async def loader_status() -> LoaderReport:
    """Empty if the loader does not run, or has not been heard of for a minute."""
    try:
        text = await redis.get("loader")
    except RedisError:
        text = None
    return LoaderReport.model_validate_json(text) if text else LoaderReport()


@api.get("/classes", dependencies=[needs(P.SCREENS_RUN)])
async def classes() -> Any:
    return await screener.request("GET", "/v1/classes")


@api.post("/screens", dependencies=[needs(P.SCREENS_RUN)])
async def screens(req: ScreenRequest) -> Any:
    return await screener.request(
        "POST", "/v1/screens", json=req.model_dump(mode="json", exclude_none=True), idempotent=True
    )


@api.post("/custom-strategies", status_code=201, dependencies=[needs(P.STRATEGIES_WRITE)])
async def save_strategy(req: CustomStrategy) -> Any:
    return await screener.request(
        "POST", "/v1/custom-strategies", json=req.model_dump(mode="json", exclude_none=True)
    )


@api.delete("/custom-strategies/{strategy_id}", dependencies=[needs(P.STRATEGIES_WRITE)])
async def delete_strategy(strategy_id: Annotated[str, Path(pattern=r"^custom_[a-z0-9_]{1,80}$")]) -> Any:
    return await screener.request("DELETE", f"/v1/custom-strategies/{strategy_id}", idempotent=False)


async def limit_backtests(user: User) -> None:
    if not await allow(redis, f"backtest:{user.username}", 10, 60, if_down=True):
        raise HTTPException(429, "at most 10 backtests a minute", {"Retry-After": "60"})


@api.post("/backtests/stocks", dependencies=[needs(P.BACKTESTS_RUN)])
async def run_stock_test(req: StockTestRequest, user: Person) -> Any:
    await limit_backtests(user)
    body = req.model_dump(mode="json", exclude_none=True)
    return await backtests.request("POST", "/v1/backtests/stocks", json=body, idempotent=True)


@api.post("/backtests", dependencies=[needs(P.BACKTESTS_RUN)])
async def run_backtest(req: BacktestRequest, user: Person) -> Any:
    await limit_backtests(user)
    return await backtests.request(
        "POST", "/v1/backtests", json=req.model_dump(mode="json", exclude_none=True)
    )


async def start_job(user: User, key: str | None, question: str, symbol: str | None = None) -> Any:
    # Each one can cost money.
    if not await allow(redis, f"research:{user.username}", 60, 3600, if_down=False):
        raise HTTPException(429, "at most 60 questions an hour", {"Retry-After": "600"})
    job = ResearchJob(
        question=question,
        owner=user.username,
        may_see_holdings=P.HOLDINGS_READ in ROLES[user.role],
        is_owner=user.username == settings.scout_user,
        symbol=symbol,
        idempotency_key=key,
    )
    # With a key, sending twice is harmless, so a failed call may be repeated.
    return await agents.request("POST", "/v1/research", json=job.model_dump(), idempotent=bool(key))


@api.post("/research", status_code=202, dependencies=[needs(P.RESEARCH_ASK)])
async def research(
    req: ResearchRequest, user: Person, idempotency_key: Annotated[IdempotencyKey | None, Header()] = None
) -> Any:
    return await start_job(user, idempotency_key, req.question)


@api.get("/research/{job_id}", dependencies=[needs(P.RESEARCH_ASK)])
async def research_result(job_id: UUID, user: Person) -> Any:
    owner = None if P.RESEARCH_READ_ALL in ROLES[user.role] else user.username
    return await agents.request("GET", f"/v1/research/{job_id}", params={"owner": owner} if owner else None)


@api.get("/holdings", dependencies=[needs(P.HOLDINGS_READ)])
async def holdings() -> Any:
    return await market.request("GET", "/v1/holdings")


@api.get("/chart/{symbol}", dependencies=[needs(P.SCREENS_RUN)])
async def chart(symbol: Symbol, span: Annotated[ChartRange, Query(alias="range")] = "1y") -> Any:
    return await market.request("GET", f"/v1/chart/{quote(symbol, safe='')}", params={"range": span})


@api.get("/quotes", dependencies=[needs(P.SCREENS_RUN)])
async def quotes() -> Any:
    """The live prices, for the page to refresh its tables."""
    return (await market.request("GET", "/v1/today"))["quotes"]


@api.post("/advice", dependencies=[needs(P.ADVICE_READ)])
async def suggestions(req: AdviceRequest) -> Any:
    return await screener.request("POST", "/v1/advice", json=req.model_dump(mode="json"), idempotent=True)


@api.post("/advice/explain", status_code=202, dependencies=[needs(P.ADVICE_READ)])
async def explain_suggestion(
    req: ExplainRequest, user: Person, idempotency_key: Annotated[IdempotencyKey | None, Header()] = None
) -> Any:
    """A job like a question. The page reads the answer from /api/research/{job_id}."""
    return await start_job(user, idempotency_key, f"Explain the suggestion for {req.symbol}", req.symbol)


@api.post("/advice/backtest/stocks", dependencies=[needs(P.ADVICE_READ)])
async def test_the_rules_on_stocks(req: ChosenStocks, user: Person) -> Any:
    await limit_backtests(user)
    return await backtests.request(
        "POST", "/v1/advice/backtest/stocks", json=req.model_dump(), idempotent=True
    )


@api.post("/advice/backtest", dependencies=[needs(P.ADVICE_READ)])
async def test_the_rules(user: Person) -> Any:
    await limit_backtests(user)
    return await backtests.request("POST", "/v1/advice/backtest", idempotent=True)


@api.get("/system", dependencies=[needs(P.SYSTEM_READ)])
async def system(days: Annotated[int, Query(ge=1, le=90)] = 7) -> dict[str, Any]:
    plugins, llm = await asyncio.gather(
        screener.request("GET", "/v1/plugins"),
        agents.request("GET", "/v1/llm-summary", params={"days": days}),
    )
    return {"plugins": plugins, "llm": llm}


@api.post("/allocations", dependencies=[needs(P.ORDERS_PLAN)])
async def suggest_allocation(req: AllocationRequest) -> Any:
    return await orders.request("POST", "/v1/allocations", json=req.model_dump(mode="json"), idempotent=True)


@api.post("/tax", dependencies=[needs(P.ORDERS_PLAN)])
async def tax_of_a_sale(req: TaxRequest) -> Any:
    return await orders.request("POST", "/v1/tax", json=req.model_dump(mode="json"), idempotent=True)


@api.post("/order-plans", status_code=201, dependencies=[needs(P.ORDERS_PLAN)])
async def create_order_plan(
    req: PlanRequest, user: Person, idempotency_key: Annotated[IdempotencyKey, Header()]
) -> Any:
    draft = PlanDraft(**req.model_dump(), owner=user.username, idempotency_key=idempotency_key)
    return await orders.request("POST", "/v1/plans", json=draft.model_dump(mode="json"), idempotent=True)


@api.get("/order-plans", dependencies=[needs(P.ORDERS_PLAN)])
async def order_plans() -> Any:
    return await orders.request("GET", "/v1/plans")


@api.post("/order-plans/{plan_id}/cancel", dependencies=[needs(P.ORDERS_PLAN)])
async def cancel_order_plan(plan_id: UUID) -> Any:
    return await orders.request("POST", f"/v1/plans/{plan_id}/cancel")


# ---------------- routes for the order desk ----------------
desk = APIRouter(prefix="/api/desk", dependencies=[Depends(order_desk)])


@desk.get("/plans")
async def desk_plans() -> Any:
    return await orders.request("GET", "/v1/desk/plans")


@desk.post("/plans/{plan_id}/claim")
async def desk_claim(plan_id: UUID) -> Any:
    return await orders.request("POST", f"/v1/desk/plans/{plan_id}/claim")


@desk.put("/plans/{plan_id}/lines/{line}")
async def desk_report(plan_id: UUID, line: int, report: LineReport) -> Any:
    return await orders.request("PUT", f"/v1/desk/plans/{plan_id}/lines/{line}", json=report.model_dump())


# ---------------- routes for scripts/claude.sh ----------------
bridge = APIRouter(prefix="/api/claude", dependencies=[Depends(claude_program)])


@bridge.post("/next")
async def claude_next() -> Any:
    return await claude.request("POST", "/v1/claude/next")


@bridge.post("/replies/{question_id}")
async def claude_reply(question_id: UUID, reply: ClaudeReply) -> Any:
    return await claude.request("POST", f"/v1/claude/replies/{question_id}", json=reply.model_dump())


# ---------------- routes for the collector ----------------
ingest = APIRouter(prefix="/api/ingest", dependencies=[Depends(collector)])


@ingest.put("/instruments")
async def put_instruments(items: Annotated[list[Instrument], Body(max_length=10_000)]) -> Any:
    return await market.request("PUT", "/v1/instruments", json=[i.model_dump() for i in items])


@ingest.put("/classes")
async def put_classes(items: Annotated[list[StockClass], Body(max_length=10_000)]) -> Any:
    return await market.request("PUT", "/v1/classes", json=[i.model_dump() for i in items])


@ingest.put("/trades")
async def put_trades(items: Annotated[list[Trade], Body(max_length=10_000)]) -> Any:
    return await market.request("PUT", "/v1/trades", json=[i.model_dump(mode="json") for i in items])


@ingest.put("/candles")
async def put_candles(batch: CandleBatch) -> Any:
    return await market.request("PUT", "/v1/candles", json=batch.model_dump(mode="json"))


@ingest.put("/minutes")
async def put_minutes(batch: MinuteBatch) -> Any:
    return await market.request("PUT", "/v1/minutes", json=batch.model_dump(mode="json"))


@ingest.put("/features/{symbol}")
async def rebuild_features(symbol: Symbol) -> Any:
    return await market.request("PUT", f"/v1/features/{quote(symbol, safe='')}")


@ingest.put("/holdings")
async def put_holdings(items: Annotated[list[Holding], Body(max_length=2000)]) -> Any:
    return await market.request("PUT", "/v1/holdings", json=[i.model_dump() for i in items])


@ingest.put("/quotes")
async def put_quotes(items: Annotated[list[Quote], Body(max_length=10_000)]) -> Any:
    return await market.request("PUT", "/v1/quotes", json=[i.model_dump(mode="json") for i in items])


@ingest.put("/accounts")
async def put_accounts(items: Annotated[list[Accounts], Body(max_length=10_000)]) -> Any:
    return await market.request("PUT", "/v1/accounts", json=[i.model_dump(mode="json") for i in items])


@ingest.put("/news")
async def put_news(items: Annotated[list[NewsItem], Body(max_length=10_000)]) -> Any:
    return await market.request("PUT", "/v1/news", json=[i.model_dump(mode="json") for i in items])


@ingest.put("/loader")
async def put_loader(report: LoaderReport) -> dict[str, str]:
    await redis.set("loader", report.model_dump_json(), ex=60)
    return {"status": "ok"}


@ingest.get("/sync-state")
async def sync_state() -> Any:
    return await market.request("GET", "/v1/sync-state")


app.include_router(api)
app.include_router(ingest)
app.include_router(desk)
app.include_router(bridge)


# ---------------- web page ----------------
@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/static/{name}", include_in_schema=False)
async def static(name: str) -> FileResponse:
    if name not in ("app.js", "chart.js", "style.css"):
        raise HTTPException(404)
    return FileResponse(STATIC / name, headers={"Cache-Control": "no-cache"})
