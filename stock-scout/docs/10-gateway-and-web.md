# 10 Gateway and web page

The gateway is the only service that a browser can reach. It checks who is calling and what they may do, limits how often, and passes on a fixed list of routes.

## 1. Security functions

**`scout/gateway/security.py`**

```python
"""Password hashing, session tokens and rate limits."""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta

import jwt
import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

log = structlog.get_logger()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=2**26)
    # Colons, not dollar signs: Docker Compose would try to expand a dollar sign in .env.
    return f"scrypt:15:8:1:{salt.hex()}:{digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, log_n, r, p, salt, digest = stored.split(":")
        got = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt), n=2 ** int(log_n), r=int(r), p=int(p), maxmem=2**26
        )
        return hmac.compare_digest(got.hex(), digest)
    except ValueError:
        return False


def issue_token(user: str, secret: str, minutes: int) -> str:
    now = datetime.now(UTC)
    claims = {"sub": user, "iat": now, "exp": now + timedelta(minutes=minutes), "aud": "stock-scout"}
    return jwt.encode(claims, secret, algorithm="HS256")


def read_token(token: str, secret: str) -> str | None:
    try:
        # The algorithm is fixed here; it is never taken from the token.
        claims = jwt.decode(
            token, secret, algorithms=["HS256"], audience="stock-scout", options={"require": ["exp", "sub"]}
        )
        return claims["sub"]
    except jwt.InvalidTokenError:
        return None


async def allow(redis: Redis, key: str, limit: int, seconds: int, *, if_down: bool) -> bool:
    """Fixed-window counter in Redis, so that all gateway replicas share one count.
    `if_down` says what happens without Redis: reads continue, logins do not."""
    try:
        name = f"rate:{key}:{seconds}"
        async with redis.pipeline(transaction=True) as p:
            p.incr(name)
            p.expire(name, seconds, nx=True)
            count, _ = await p.execute()
        return int(count) <= limit
    except RedisError:
        log.error("rate_limiter_unavailable", allowed=if_down)
        return if_down
```


## 2. Roles

**`scout/gateway/permissions.py`**

```python
"""Who may do what. One table, used by the gateway for every route."""

from enum import StrEnum


class Permission(StrEnum):
    SCREENS_RUN = "screens:run"
    BACKTESTS_RUN = "backtests:run"
    RESEARCH_ASK = "research:ask"
    RESEARCH_READ_ALL = "research:read-all"
    STRATEGIES_WRITE = "strategies:write"
    HOLDINGS_READ = "holdings:read"
    SYSTEM_READ = "system:read"
    ORDERS_PLAN = "orders:plan"
    ADVICE_READ = "advice:read"


_VIEWER = {Permission.SCREENS_RUN}
_ANALYST = _VIEWER | {Permission.BACKTESTS_RUN, Permission.RESEARCH_ASK, Permission.STRATEGIES_WRITE}

ROLES: dict[str, frozenset[Permission]] = {
    "viewer": frozenset(_VIEWER),
    "analyst": frozenset(_ANALYST),
    # Only the owner of the Zerodha account should be an admin. This role sees the holdings, gets
    # suggestions (giving them to other people may need a registration with SEBI) and prepares orders.
    # Placing them needs the order desk and the Kite session on top.
    "admin": frozenset(Permission),
}
```


**`scout/gateway/users.py`**

```python
"""The people who may sign in. Managed on the command line, so no web page can create an admin.

docker compose exec gateway python -m scout.gateway.users add ravi analyst
docker compose exec gateway python -m scout.gateway.users role ravi viewer
docker compose exec gateway python -m scout.gateway.users password ravi
docker compose exec gateway python -m scout.gateway.users disable ravi
docker compose exec gateway python -m scout.gateway.users list
"""

import argparse
import getpass
import os
import sys
import time
from dataclasses import dataclass

import psycopg

from scout.common.db import Pool
from scout.gateway.permissions import ROLES
from scout.gateway.security import hash_password

CACHE_SECONDS = 30


@dataclass(frozen=True)
class User:
    username: str
    password_hash: str
    role: str


class Users:
    """Looks people up on every request, with a short cache. The session itself carries only the name,
    so a changed role or a disabled account takes effect within 30 seconds, not when the session ends."""

    def __init__(self, pool: Pool) -> None:
        self.pool = pool
        self._cache: dict[str, tuple[float, User | None]] = {}

    async def get(self, username: str, *, fresh: bool = False) -> User | None:
        cached = self._cache.get(username)
        if cached and not fresh and time.monotonic() - cached[0] < CACHE_SECONDS:
            return cached[1]
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "select username, password_hash, role from users where username = %s and not disabled",
                (username,),
            )
            row = await cur.fetchone()
        user = User(**row) if row else None
        if len(self._cache) > 1000:  # names that do not exist must not fill the memory
            self._cache.clear()
        self._cache[username] = (time.monotonic(), user)
        return user

    async def ensure_first_admin(self, username: str, password_hash: str) -> None:
        """Creates the admin from .env if nobody exists yet. Several replicas may try at once."""
        async with self.pool.connection() as conn:
            await conn.execute(
                """insert into users (username, password_hash, role) select %s, %s, 'admin'
                   where not exists (select 1 from users) on conflict do nothing""",
                (username, password_hash),
            )


def ask_password() -> str:
    password = getpass.getpass("Password (12 characters or more): ")
    if len(password) < 12:
        sys.exit("The password is too short.")
    if password != getpass.getpass("Repeat the password: "):
        sys.exit("The passwords differ.")
    return hash_password(password)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("action", choices=["add", "role", "password", "disable", "enable", "list"])
    parser.add_argument("username", nargs="?")
    parser.add_argument("role", nargs="?", choices=list(ROLES))
    args = parser.parse_args()
    if args.action != "list" and not args.username:
        parser.error("name the user")
    if args.action in ("add", "role") and not args.role:
        parser.error("name the role: " + ", ".join(ROLES))
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        if args.action == "list":
            for name, role, disabled in conn.execute("select username, role, disabled from users order by 1"):
                print(f"{name:<20} {role:<8} {'disabled' if disabled else ''}")
            return
        if args.action == "add":
            try:
                conn.execute(
                    "insert into users (username, password_hash, role) values (%s, %s, %s)",
                    (args.username, ask_password(), args.role),
                )
            except psycopg.errors.UniqueViolation:
                sys.exit("This name exists already.")
            except psycopg.errors.CheckViolation:
                sys.exit("Use 2 to 40 lower-case letters, digits, dots, dashes or underscores.")
            print("done")
            return
        column, value = {
            "role": ("role", args.role),
            "password": ("password_hash", ask_password() if args.action == "password" else None),
            "disable": ("disabled", True),
            "enable": ("disabled", False),
        }[args.action]
        done = conn.execute(f"update users set {column} = %s where username = %s", (value, args.username))  # noqa: S608
        if done.rowcount == 0:
            sys.exit("No such user.")
        left = conn.execute("select count(*) from users where role = 'admin' and not disabled").fetchone()
        if left and left[0] == 0:
            conn.rollback()
            sys.exit("Nothing changed: this is the last admin.")
    print("done")


if __name__ == "__main__":
    main()
```


| | Viewer | Analyst | Admin |
|---|---|---|---|
| Run screens | yes | yes | yes |
| Backtests, questions to the agents, saving criteria | no | yes | yes |
| Suggestions, allocations, order plans, holdings, other people's questions, the System view | no | no | yes |

The name and password from `.env` create the first admin. Add more people on the command line:

```bash
docker compose exec gateway python -m scout.gateway.users add ravi analyst
docker compose exec gateway python -m scout.gateway.users list
```

Only the owner of the Zerodha account should be an admin, because this role sees the holdings and prepares orders. Before you give anyone else access, read the legal limits in guide 15.

## 3. The gateway

**`scout/gateway/app.py`**

```python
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
```


| Limit | Value | Without Redis |
|---|---|---|
| Sign-in attempts | 5 a minute per address | refused |
| Requests | 120 a minute | allowed |
| Backtests | 10 a minute | allowed |
| Questions and explanations | 60 an hour | refused, since they can cost money |

The session is kept in a cookie that scripts on the page cannot read and that other sites cannot send. It lasts for an hour.

The collector, the order desk and the Claude program do not use your password. Each has its own key, which works only for the `/api/ingest`, the `/api/desk` or the `/api/claude` routes. Your browser session cannot use those.

## 4. The web page

Three files, without a framework or a build step.

**`scout/gateway/static/index.html`**

```html
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stock Scout</title>
<link rel="stylesheet" href="/static/style.css">
<script src="/static/chart.js" defer></script>
<script src="/static/app.js" defer></script>
</head>
<body>
<header>
  <h1>Stock Scout</h1>
  <p id="as-of"></p>
  <button id="advice" class="quiet" data-needs="advice:read" hidden>Suggestions</button>
  <button id="holdings" class="quiet" data-needs="advice:read" hidden>Holdings</button>
  <button id="orders" class="quiet" data-needs="orders:plan" hidden>Orders</button>
  <button id="system" class="quiet" data-needs="system:read" hidden>System</button>
  <button id="logout" class="quiet" hidden>Sign out</button>
</header>
<p id="loader" role="status" hidden></p>

<main id="login" hidden>
  <form id="login-form" class="narrow">
    <h2>Sign in</h2>
    <label>Name <input name="username" autocomplete="username" required></label>
    <label>Password <input name="password" type="password" autocomplete="current-password" required></label>
    <button>Sign in</button>
    <p class="error" role="alert"></p>
  </form>
</main>

<main id="app" hidden>
  <section class="controls" aria-label="Screen settings">
    <form id="ask" data-needs="research:ask">
      <h2>Ask the agents</h2>
      <label for="question">Describe the stocks you want to find</label>
      <textarea id="question" name="question" rows="3" maxlength="600" required
        placeholder="Stocks well below their all-time high that have stayed under the 200-day average"></textarea>
      <button>Ask</button>
    </form>

    <form id="screen">
      <h2>Run a screen yourself</h2>
      <div id="parts"></div>
      <button type="button" id="add-part" class="quiet">+ Add strategy</button>
      <label id="need-row" hidden>A stock must match <select id="need"></select></label>
      <label>Least traded value, ₹ crore a day <input id="turnover" type="number" min="0" step="any" value="5"></label>
      <details id="spread">
        <summary>Sector and size</summary>
        <div id="sizes" class="ticks" role="group" aria-label="Size of the company"></div>
        <label>Most stocks from one sector <input id="per-sector" type="number" min="1" max="50" placeholder="no limit"></label>
        <div id="sectors" class="ticks" role="group" aria-label="Sectors"></div>
        <p class="note">Nothing ticked means all.</p>
      </details>
      <fieldset>
        <legend>Extra criteria</legend>
        <div id="rules"></div>
        <button type="button" id="add-rule" class="quiet">Add a criterion</button>
      </fieldset>
      <div class="two">
        <label>Sort by <select id="rank"></select></label>
        <label>Show <input id="limit" type="number" min="1" max="200" value="20"></label>
      </div>
      <div class="actions">
        <button>Run screen</button>
        <button type="button" id="backtest" class="quiet" data-needs="backtests:run">Backtest</button>
        <button type="button" id="save" class="quiet" data-needs="strategies:write">Save as strategy</button>
        <button type="button" id="delete" class="quiet" hidden>Delete</button>
      </div>
      <div class="try-one">
        <label>One stock <input id="one-stock" maxlength="30" autocapitalize="characters" autocomplete="off" spellcheck="false" placeholder="INFY"></label>
        <div class="actions">
          <button type="button" id="graph-one" class="quiet">Graph</button>
          <button type="button" id="test-one" class="quiet" data-needs="backtests:run">Test these settings on it</button>
        </div>
      </div>
    </form>
  </section>
  <section id="output" aria-live="polite"><p class="empty">Ask a question or run a screen. Results appear here.</p></section>
</main>
<dialog id="graph-box" aria-labelledby="graph-title">
  <button type="button" id="graph-close" class="quiet back">← Back</button>
  <h2 id="graph-title"></h2>
  <div id="graph-place"></div>
</dialog>
</body>
</html>
```


**`scout/gateway/static/style.css`**

```css
:root {
  --ink: #17211f; --soft: #55645f; --line: #d5ddd9; --ground: #f4f7f5; --panel: #fff;
  --accent: #0b6b57; --warn: #8a4b00; --bad: #a32020;
  color-scheme: light dark;
}
@media (prefers-color-scheme: dark) {
  :root { --ink: #e6edea; --soft: #9db0a9; --line: #33423d; --ground: #101715; --panel: #18211e;
    --accent: #5cc7ae; --warn: #e2a65a; --bad: #f08a8a; }
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
body { margin: 0; background: var(--ground); color: var(--ink); font: 16px/1.5 system-ui, sans-serif; }
header { display: flex; flex-wrap: wrap; align-items: baseline; gap: 1rem; padding: .9rem 1.5rem; border-bottom: 1px solid var(--line); }
h1 { font-size: 1.25rem; margin: 0; }
a { color: var(--accent); }
h2 { font-size: 1.05rem; margin: 0 0 .6rem; }
#as-of { margin: 0; color: var(--soft); flex: 1; }
#app { display: grid; grid-template-columns: minmax(18rem, 23rem) minmax(0, 1fr); align-items: start; }
.controls { border-right: 1px solid var(--line); padding: 1.25rem 1.5rem 3rem; }
.controls form + form { margin-top: 1.75rem; padding-top: 1.5rem; border-top: 1px solid var(--line); }
#output { padding: 1.25rem 1.5rem 3rem; min-width: 0; }
label { display: block; margin: .7rem 0; color: var(--soft); font-size: .92rem; }
label small { display: block; }
input, select, textarea { width: 100%; margin-top: .2rem; padding: .5rem .6rem; font: inherit; color: var(--ink);
  background: var(--panel); border: 1px solid var(--line); border-radius: 5px; }
button { font: inherit; font-weight: 600; padding: .5rem .95rem; border: 1px solid var(--accent); border-radius: 5px;
  background: var(--accent); color: var(--panel); cursor: pointer; }
button.quiet { background: none; color: var(--accent); border-color: var(--line); }
button:disabled { opacity: .55; cursor: default; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
fieldset { border: 0; padding: 0; margin: 1rem 0; }
legend { padding: 0; font-size: .92rem; color: var(--soft); }
.rule { display: grid; grid-template-columns: 1fr 4.2rem 5.5rem 2.2rem; gap: .35rem; margin: .45rem 0; }
.rule button { padding: 0; margin-top: .2rem; }
.two { display: grid; grid-template-columns: 1fr 6rem; gap: .8rem; }
.actions { display: flex; flex-wrap: wrap; gap: .5rem; }
.try-one { margin-top: 1rem; padding-top: .4rem; border-top: 1px solid var(--line); }
#one-stock { text-transform: uppercase; }
#one-stock::placeholder { text-transform: none; }
.narrow { max-width: 21rem; margin: 4rem auto; padding: 0 1rem; }
.part + .part { margin-top: .4rem; }
.choice { display: flex; align-items: end; gap: .4rem; }
.choice label { flex: 1; margin-bottom: .2rem; }
.remove { padding: .5rem .8rem; }
summary { cursor: pointer; color: var(--soft); font-size: .92rem; }
.idea { margin: .3rem 0; }
#add-part { margin: .6rem 0; }
.allocate { margin-top: 1.75rem; padding-top: 1.25rem; border-top: 1px solid var(--line); }
.allocate .row { display: grid; grid-template-columns: repeat(auto-fit, minmax(11rem, 1fr)); gap: 0 1rem; align-items: end; }
.allocate td input { width: 6.5rem; margin: 0; }
table input[type=checkbox] { width: 1.15rem; height: 1.15rem; margin: 0; }
.pick th:nth-child(3), .pick td:nth-child(3), th.left, td.left { text-align: left; }
td.left { white-space: normal; min-width: 13rem; font-size: .92rem; }
.stock h3 input { width: 1.1rem; height: 1.1rem; margin: 0 .5rem 0 0; vertical-align: -.15rem; }
.reasons h4 { margin: .7rem 0 .1rem; font-size: .92rem; color: var(--soft); font-weight: 600; }
.reasons ul { margin: 0; padding-left: 1.2rem; }
.reasons > div > button { margin-top: .8rem; }
.explained:not(:empty) { margin: .8rem 0; padding: .7rem 1rem; background: var(--panel); border: 1px solid var(--line); border-radius: 5px; }
.explained dt { margin-top: .5rem; font-size: .92rem; font-weight: 600; color: var(--soft); }
.explained dd { margin: 0; }
.flag { color: var(--warn); }
/* graph */
.graph { margin: 0; }
.graph p { margin: .3rem 0; }
.graph-now { color: var(--soft); }
.graph-now strong { font-size: 1.6rem; color: var(--ink); font-variant-numeric: tabular-nums; }
.graph .up { color: var(--accent); }
.graph .down { color: var(--bad); }
.graph-plot { height: 300px; cursor: crosshair; touch-action: pan-y; user-select: none; -webkit-user-select: none; }
.graph-plot svg { display: block; }
.graph-plot text { fill: var(--soft); font-size: 12.5px; font-variant-numeric: tabular-nums; }
.graph-plot .grid { stroke: var(--line); }
.graph-plot .line { fill: none; stroke: currentColor; stroke-width: 2; stroke-linejoin: round; }
.graph-plot .area { fill: currentColor; opacity: .1; }
.graph-plot .base { stroke: var(--soft); stroke-dasharray: 2 4; }
.graph-plot .mark { fill: var(--accent); stroke: var(--ground); stroke-width: 2; }
.graph-plot .cursor line { stroke: var(--soft); stroke-dasharray: 4 3; }
.graph-plot .cursor circle { fill: currentColor; stroke: var(--ground); stroke-width: 2; }
.graph-plot .cursor rect { fill: var(--ink); }
.graph-plot .cursor .tag { fill: var(--ground); }
.graph-read { min-height: 3em; color: var(--soft); font-size: .92rem; font-variant-numeric: tabular-nums; }
.graph-tabs { display: grid; grid-template-columns: repeat(auto-fit, minmax(5.6rem, 1fr)); gap: .3rem; }
.graph-tabs button { padding: .4rem .3rem; border-color: transparent; background: none; color: var(--ink); line-height: 1.3; }
.graph-tabs button:hover { border-color: var(--line); }
.graph-tabs button[aria-selected=true] { background: var(--ground); border-color: var(--accent); }
.graph-tabs span, .graph-tabs small { display: block; }
.graph-tabs small { font-weight: 400; }
/* end of graph */
dialog { width: min(60rem, calc(100vw - 1.5rem)); max-height: calc(100vh - 1.5rem); padding: 1.1rem 1.4rem 1.4rem; color: var(--ink); background: var(--panel); border: 1px solid var(--line); border-radius: 8px; }
dialog::backdrop { background: rgb(0 0 0 / .45); }
#loader { margin: 0; padding: .5rem 1.5rem; border-bottom: 1px solid var(--line); background: var(--panel); color: var(--soft); }
#loader.login { color: var(--warn); font-weight: 600; }
.back { position: sticky; top: .6rem; z-index: 1; margin-bottom: .9rem; background: var(--panel) !important; }
.ticks { margin: .6rem 0; }
.ticks label { display: flex; align-items: center; gap: .5rem; margin: .3rem 0; color: var(--ink); }
.ticks input { width: 1.1rem; height: 1.1rem; margin: 0; }
td.kind { white-space: normal; min-width: 0; }
td.kind + td.kind { white-space: nowrap; }
.holdings td small { display: block; color: var(--soft); }
.spread { display: grid; grid-template-columns: repeat(auto-fit, minmax(17rem, 1fr)); gap: 0 2.5rem; margin: 1.5rem 0; }
.bars { display: grid; grid-template-columns: minmax(7rem, 11rem) 1fr; gap: .3rem .8rem; margin: 0; font-size: .92rem; }
.bars dd { display: flex; align-items: center; gap: .5rem; margin: 0; padding-right: 3.2rem; font-variant-numeric: tabular-nums; }
.bars dd span { flex: none; height: .7rem; min-width: 2px; background: var(--accent); border-radius: 0 3px 3px 0; }
.inline { display: flex; flex-wrap: wrap; align-items: end; gap: .8rem; margin: .4rem 0 1rem; }
.inline label { margin: 0; }
.inline input { max-width: 12rem; }
.stock-name { padding: 0; border: 0; background: none; color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }
.holdings td input[type=number] { width: 5.2rem; margin: 0; }
.stop { display: flex; align-items: center; gap: .5rem; }
#output > .actions { margin: 1rem 0; }
.risk, .warn { color: var(--warn); }
.error { color: var(--bad); }
.empty, .note { color: var(--soft); }
.scroll { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-variant-numeric: tabular-nums; }
th, td { padding: .45rem .7rem; border-bottom: 1px solid var(--line); text-align: right; white-space: nowrap; }
th { font-size: .82rem; font-weight: 600; color: var(--soft); vertical-align: bottom; white-space: normal; }
th:first-child, td:first-child, th:nth-child(2), td:nth-child(2) { text-align: left; }
table.text { margin-bottom: 1.5rem; }
table.text th, table.text td { text-align: left; white-space: normal; }
.stock { padding: .9rem 0; border-bottom: 1px solid var(--line); max-width: 48rem; }
.stock h3 { margin: 0 0 .25rem; font-size: 1rem; }
.stock p { margin: .2rem 0; }
.held { font-weight: 400; color: var(--accent); }
.trail { padding: 0; list-style: none; color: var(--soft); font-size: .92rem; }
@media (max-width: 800px) {
  #app { grid-template-columns: minmax(0, 1fr); }
  .controls { border-right: 0; border-bottom: 1px solid var(--line); }
}
```


**`scout/gateway/static/app.js`**

```javascript
"use strict";
const $ = (s) => document.querySelector(s);
let strategies = [], fields = {}, me = { permissions: [] };

/** Builds an element. Text is always set as text, never as HTML, so data cannot inject markup. */
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c != null));
  return node;
}

async function api(method, path, body, headers = {}) {
  const r = await fetch(`/api${path}`, {
    method,
    headers: { "content-type": "application/json", "x-requested-with": "stock-scout", ...headers },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && path !== "/login") show("login");
  if (!r.ok) {
    const d = data.detail;
    throw Object.assign(new Error(Array.isArray(d) ? d.map((x) => `${x.loc.at(-1)}: ${x.msg}`).join("; ") : d || "Something went wrong. Try again."), { status: r.status });
  }
  return data;
}

function show(view) {
  if (view === "login") forgetScreens(); // the next person must not be able to go back to them
  $("#login").hidden = view !== "login";
  $("#app").hidden = view !== "app";
  $("#logout").hidden = view !== "app";
  if (view !== "app") $("#loader").hidden = true;
  // Hiding is a convenience. The gateway checks every request itself.
  document.querySelectorAll("[data-needs]").forEach((n) => { n.hidden = view !== "app" || !may(n.dataset.needs); });
}

const may = (permission) => me.permissions.includes(permission);

// ---------- screens and the way back ----------
// Every screen is kept as it was left, with its ticks and numbers. The button of the browser works too.
const screens = [{ nodes: [...$("#output").childNodes], y: 0 }];
let current = 0, working = false;
history.replaceState({ screen: 0 }, "");

function draw() {
  const back = current ? el("button", { type: "button", className: "quiet back", textContent: "← Back", onclick: () => history.back() }) : null;
  $("#output").replaceChildren(...[back, ...screens[current].nodes].filter(Boolean));
  refreshLive();
}

/** A new screen. */
function output(...nodes) {
  if (!working) screens[current].y = scrollY;
  working = false;
  screens.length = ++current;
  screens.push({ nodes: nodes.filter(Boolean), y: 0 });
  history.pushState({ screen: current }, "");
  draw();
  $("#output").scrollIntoView({ block: "start" }); // the form can be longer than the window
}

/** Shows new content on the same screen. */
function redraw(...nodes) { screens[current].nodes = nodes.filter(Boolean); draw(); }

/** What is seen while the work runs. It is not a screen of its own, so nobody comes back to it. */
function progress(...nodes) {
  if (!working) screens[current].y = scrollY;
  working = true;
  $("#output").replaceChildren(...nodes);
  $("#output").scrollIntoView({ block: "start" });
}

function forgetScreens() {
  screens.length = 1; current = 0;
  if ($("#graph-box").open) $("#graph-box").close();
  history.replaceState({ screen: 0 }, "");
  draw();
}

addEventListener("popstate", (e) => {
  if ($("#graph-box").open && !e.state?.graph) $("#graph-box").close();
  const wanted = screens[e.state?.screen] ? e.state.screen : 0;
  if (wanted === current && !working) return;
  if (!working) screens[current].y = scrollY;
  working = false;
  current = wanted;
  draw();
  scrollTo(0, screens[current].y);
});
const fail = (e) => output(el("p", { className: "error", role: "alert", textContent: e.message }));
const number = (v) => (v == null ? "–" : v.toLocaleString("en-IN", { maximumFractionDigits: 2 }));

/** Disables the button while the work runs, so that a double click does not run it twice. */
async function busy(button, work) {
  button.disabled = true;
  try { await work(); } catch (e) { fail(e); } finally { button.disabled = false; }
}

// ---------- settings ----------
async function load(selected) {
  [me, strategies, fields] = await Promise.all([api("GET", "/me"), api("GET", "/strategies"), api("GET", "/fields")]);
  $("#rank").replaceChildren(new Option("best fit, or the strategy's own order", ""), ...Object.keys(fields).map((f) => new Option(f, f)));
  $("#parts").replaceChildren();
  addPart(selected);
  show("app");
  await Promise.all([loadClasses(), askLoader()]);
}

/** The sectors and sizes to choose from. Without them the page works as before. */
async function loadClasses() {
  let found = { sector: {}, size: {} };
  try { found = await api("GET", "/classes"); } catch { /* no prices yet */ }
  const ticks = (place, counts, order) => {
    const before = ticked(place);
    $(place).replaceChildren(...order.map((name) => el("label", {}, el("input", { type: "checkbox", value: name, checked: before.includes(name) }), ` ${name} (${number(counts[name])})`)));
  };
  ticks("#sizes", found.size, ["Large", "Mid", "Small", "not known"].filter((s) => found.size[s]));
  ticks("#sectors", found.sector, Object.keys(found.sector).sort((a, b) => (a === "not known") - (b === "not known")));
  if (!$("#sizes").children.length) $("#sizes").replaceChildren(el("p", { className: "note", textContent: "Large, mid or small is not known yet. Run scripts/download.sh sizes." }));
  if (!$("#sectors").children.length) $("#sectors").replaceChildren(el("p", { className: "note", textContent: "The sectors are not known yet. They come from the column Industry in data/universe.csv." }));
}
const ticked = (place) => [...document.querySelectorAll(`${place} input:checked`)].map((i) => i.value);

const byId = (id) => strategies.find((s) => s.id === id);
const parts = () => [...document.querySelectorAll(".part")];

/** One strategy with its settings. The + button adds more of them. */
function addPart(selected) {
  const used = parts().map((p) => p.querySelector(".strategy").value);
  // A saved combination already consists of several strategies, so it can only stand first.
  const choices = strategies.filter((s) => !used.length || !s.parts.length);
  const select = el("select", { className: "strategy" }, ...choices.map((s) => new Option(s.name, s.id)));
  select.value = selected ?? choices.find((s) => !used.includes(s.id))?.id;
  const remove = el("button", { type: "button", className: "quiet remove", textContent: "×", ariaLabel: "Remove this strategy", onclick: () => { part.remove(); arrange(); } });
  const weight = el("label", { className: "weight" }, "Counts ", el("input", { type: "number", min: 0.1, max: 10, step: 0.1, value: 1 }), el("small", { textContent: "times as much as a strategy with 1" }));
  const about = el("details", {}, el("summary", { textContent: "Idea, settings and weight" }), el("p", { className: "idea" }), el("p", { className: "risk" }), el("div", { className: "params" }), weight);
  about.addEventListener("invalid", () => { about.open = true; }, true); // a wrong value must not hide in a closed box
  const part = el("div", { className: "part" }, el("div", { className: "choice" }, el("label", {}, "Strategy ", select), remove), about);
  select.onchange = () => { describe(part); arrange(); };
  $("#parts").append(part);
  parts().forEach((p) => { p.querySelector("details").open = false; });
  describe(part);
  arrange();
}

function describe(part) {
  const s = byId(part.querySelector(".strategy").value);
  part.querySelector(".idea").textContent = s.idea;
  part.querySelector(".risk").textContent = s.risk;
  part.querySelector(".params").replaceChildren(...Object.entries(s.params).map(([name, p]) =>
    el("label", { textContent: name.replaceAll("_", " ") },
      el("input", { type: "number", step: "any", name, value: p.default }),
      el("small", { textContent: p.description }))));
}

/** Shows what only makes sense with several strategies, and keeps the "must match" choice in step. */
function arrange() {
  const n = parts().length, before = Number($("#need").value) || 1;
  parts().forEach((p) => {
    for (const only of [".weight", ".remove", "summary"]) p.querySelector(only).hidden = n < 2;
    if (n < 2) p.querySelector("details").open = true;
  });
  $("#need-row").hidden = n < 2;
  $("#need").replaceChildren(...Array.from({ length: n }, (_, i) => i + 1).map((k) =>
    new Option(k === 1 ? "at least one, best fit first" : k === n ? `all ${n}` : `at least ${k} of ${n}`, k)));
  $("#need").value = Math.min(before, n);
  $("#add-part").disabled = n >= 8;
  $("#delete").hidden = n > 1 || !byId(parts()[0].querySelector(".strategy").value).custom || !may("strategies:write");
}

function addRule() {
  const row = el("div", { className: "rule" },
    el("select", { ariaLabel: "Field" }, ...Object.entries(fields).map(([k, v]) => el("option", { value: k, textContent: k, title: v }))),
    el("select", { ariaLabel: "Comparison" }, ...["<", "<=", ">", ">="].map((o) => new Option(o, o))),
    el("input", { type: "number", step: "any", required: true, ariaLabel: "Value" }),
    el("button", { type: "button", className: "quiet", textContent: "×", ariaLabel: "Remove criterion" }));
  row.lastChild.onclick = () => row.remove();
  $("#rules").append(row);
}

function readForm() {
  const [first, ...more] = parts().map((p) => ({
    strategy_id: p.querySelector(".strategy").value,
    params: Object.fromEntries([...p.querySelectorAll(".params input")].map((i) => [i.name, Number(i.value)])),
    weight: Number(p.querySelector(".weight input").value),
  }));
  const extra_rules = [...document.querySelectorAll(".rule")].map((r) => ({
    field: r.children[0].value, op: r.children[1].value, value: Number(r.children[2].value) }));
  const form = { ...first, more, extra_rules, min_turnover_cr: Number($("#turnover").value), limit: Number($("#limit").value),
    sectors: ticked("#sectors"), sizes: ticked("#sizes") };
  if ($("#per-sector").value) form.per_sector = Number($("#per-sector").value);
  if (more.length) form.need = Number($("#need").value); // a saved combination alone keeps its own number
  return form;
}

// ---------- results ----------
const label = (field) => ({ fit: "Fit, 0 to 100", strategies_matched: "Strategies matched" }[field] ?? field.replaceAll("_", " "));

/** What a company does and how large it is, in one line. */
const kind = (r) => [r.sector, r.size ? `${r.size} cap` : ""].filter(Boolean).join(", ");

/** "Healthcare 4, Power 2": how the stocks of a list are spread. */
function counts(rows, key) {
  const n = {};
  for (const r of rows) n[r[key] || "not known"] = (n[r[key] || "not known"] ?? 0) + 1;
  return Object.entries(n).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${k} ${v}`).join(", ");
}
const spreadNote = (rows) => (rows.some((r) => r.sector || r.size)
  ? el("p", { className: "note", textContent: `Spread of these ${rows.length}: ${counts(rows, "sector")}. By size: ${counts(rows, "size")}.` }) : null);

function heading(result) {
  $("#as-of").textContent = `Prices as of ${result.as_of}`;
  const several = result.parts.length > 1;
  return el("div", {},
    el("h2", { textContent: result.strategy_name }),
    el("p", { className: "note", textContent: `${result.matched} of ${result.universe_size} stocks matched. Sorted by ${label(result.rank_by)}, ${result.descending ? "highest" : "lowest"} first.` }),
    spreadNote(result.rows),
    several ? el("p", { className: "note", textContent: result.parts.map((p) => `${p.name}: ${p.matched}`).join(" · ") }) : null,
    ...result.notes.map((n) => el("p", { className: "warn", textContent: n })),
    result.stale ? el("p", { className: "warn", textContent: "Market data is unavailable right now. These figures come from the last copy." }) : null);
}

function table(result, asked) {
  if (!result.rows.length) return el("p", { className: "empty", textContent: "No stock matched. Loosen a criterion and run it again." });
  const columns = Object.keys(result.rows[0].metrics), several = result.parts.length > 1, plan = may("orders:plan"), test = may("backtests:run"), tick = plan || test;
  const names = Object.fromEntries(result.parts.map((p) => [p.strategy_id, p.name]));
  const boxes = [];
  const rows = result.rows.map((r) => {
    const box = el("input", { type: "checkbox", ariaLabel: `Choose ${r.symbol}` });
    boxes.push([box, r]);
    return el("tr", {}, tick ? el("td", {}, box) : null, el("td", { textContent: r.rank }), el("td", {}, stock(r.symbol, r.name)), el("td", { className: "left kind", textContent: r.sector || "–" }), el("td", { className: "left kind", textContent: r.size || "–" }), liveCell(r.symbol),
      several ? el("td", { className: "left", textContent: r.matched_by.map((id) => names[id]).join(", ") }) : null,
      ...columns.map((c) => el("td", { textContent: number(r.metrics[c]) })));
  });
  const heads = [...(tick ? [el("th", { textContent: "" })] : []), ...["#", "Stock"].map((t) => el("th", { textContent: t })), ...["Sector", "Size"].map((t) => el("th", { className: "left", textContent: t })), el("th", { className: "live", hidden: true, textContent: "Now, today" }), ...(several ? [el("th", { className: "left", textContent: "Matched by" })] : []),
    ...columns.map((c) => el("th", { textContent: label(c), title: fields[c] ?? "" }))];
  const view = el("div", {}, el("div", { className: "scroll" }, el("table", { className: tick ? "pick" : "" }, el("thead", {}, el("tr", {}, ...heads)), el("tbody", {}, ...rows))));
  const ticked = () => boxes.filter(([b]) => b.checked).map(([, r]) => r);
  if (test) view.append(testTicked(ticked, (symbols) => testStocks(asked, symbols), "Tick stocks to see how these settings worked on each of them in the past."));
  if (may("advice:read")) {
    const ask = el("button", { type: "button", className: "quiet", textContent: "Suggestions for these stocks" });
    ask.onclick = () => busy(ask, async () => output(...adviceView(await api("POST", "/advice", { symbols: result.rows.slice(0, 50).map((r) => r.symbol) }), "Suggestions for these stocks")));
    view.append(el("p", {}, ask));
  }
  if (plan) view.append(allocationForm(ticked, several));
  return view;
}

// ---------- testing chosen stocks on the past ----------
/** The settings of a screen as a test of chosen stocks. How to sort and how many to show do not matter for it. */
const testStocks = (asked, symbols) => {
  const { rank_by, limit, sectors, sizes, per_sector, ...settings } = asked;
  return api("POST", "/backtests/stocks", { ...settings, symbols });
};

function testTicked(ticked, run, note, name = "Test ticked stocks on the past") {
  const button = el("button", { type: "button", className: "quiet", textContent: name });
  const error = el("p", { className: "error", role: "alert" });
  button.onclick = () => busy(button, async () => {
    error.textContent = "";
    const symbols = ticked().map((r) => r.symbol);
    try {
      if (!symbols.length) throw new Error("Tick at least one stock first.");
      if (symbols.length > 20) throw new Error("At most 20 stocks in one test.");
      output(...stockTestView(await run(symbols)));
    } catch (x) { error.textContent = x.message; }
  });
  return el("div", {}, el("p", {}, button), el("p", { className: "note", textContent: note }), error);
}

const months = (n) => (n === 1 ? "1\u00a0month" : `${n}\u00a0months`);

function stockTestView(t) {
  const main = t.horizons.find((h) => h.months === t.main_months), one = t.stocks.length === 1;
  const names = t.stocks.map((s) => s.symbol).join(", ");
  return [
    el("h2", { textContent: `${t.strategy_name}, tested on ${names}` }),
    el("p", {}, el("strong", { textContent: t.reading })),
    main.matches ? el("p", { textContent: `It matched at ${main.matches} month ends that are at least ${months(t.main_months)} ago. In the ${months(t.main_months)} after them, ${one ? "the stock" : "the stocks"} returned ${signed(main.average_pct)} on average. Usually, ${one ? "it" : "they"} returned ${signed(main.usual_pct)} in ${months(t.main_months)}.` }) : null,
    main.luck_pct == null ? null : el("p", { textContent: `Luck check: the same pattern of purchases was moved to all other months. In ${number(main.luck_pct)}% of the positions the difference was at least as large.` }),
    ...t.not_tested.map((x) => el("p", { className: "warn", textContent: `${x.symbol} was not tested: ${x.reason}.` })),
    one ? priceChart(t) : null,
    el("h3", { textContent: "What followed the matches" }),
    grid(["After", "Matches", "Separate occasions", "Return after a match", "Usual return", "Average of all stocks, same months", "Ended with a gain", "Luck check"],
      t.horizons.map((h) => [months(h.months), h.matches, h.separate, signed(h.average_pct), signed(h.usual_pct), signed(h.market_pct), h.gained_pct == null ? null : `${h.gained_pct}%`, h.luck_pct == null ? null : `${number(h.luck_pct)}%`])),
    el("h3", { textContent: "In the stock only while it matched, or all the time" }),
    grid(["Stock", "Months invested", "Return by the rule", "The same after tax", "Return if held", "The same after tax", "Worst fall by the rule", "Worst fall if held", `Matches`, `${months(t.main_months)} after a match`, `Usual ${months(t.main_months)}`],
      t.stocks.map((s) => [stock(s.symbol, s.name), `${s.months_invested} of ${s.months_tested}`, signed(s.rule_total_pct), signed(s.rule_after_tax_pct), signed(s.hold_total_pct), signed(s.hold_after_tax_pct), signed(s.rule_worst_fall_pct), signed(s.hold_worst_fall_pct), s.matches, signed(s.average_pct), signed(s.usual_pct)])),
    el("p", { className: "note", textContent: `Decided once a month, from ${t.first} to ${t.last}. Costs of ${number(t.cost_pct)}% for buying and selling are taken off. Money that is not in the stock earns nothing here. Tax: ${t.tax_rules}, for ₹${number(t.amount)} in each stock, sold on the last day.` }),
    t.occasions.length ? el("details", {}, el("summary", { textContent: `All ${t.occasions.length} matches` }),
      grid(["Date", "Stock", "Price", "1 month later", "3 months later", "6 months later"], t.occasions.map((o) => [o.date, o.symbol, `₹${number(o.price)}`, ...["1", "3", "6"].map((h) => signed(o.after[h]))]))) : null,
    el("ul", {}, ...t.caveats.map((c) => el("li", { className: "note", textContent: c }))),
  ].filter(Boolean);
}

/** The price at each month end, with a dot where the strategy matched. */
function priceChart(t) {
  const p = t.prices, marks = p.flatMap((d, i) => (d.matched ? [i] : []));
  if (p.length < 2) return null;
  return el("div", {}, graph({ data: { t: p.map((d) => d.date), c: p.map((d) => d.close) }, marks, label: t.stocks[0].symbol }),
    el("p", { className: "note", textContent: "Price at each month end. A dot marks a month end on which the strategy matched." }));
}

// ---------- graphs ----------
function openGraph(symbol) {
  const load = async (range) => {
    const d = await api("GET", `/chart/${encodeURIComponent(symbol)}?range=${range}`);
    $("#graph-title").textContent = d.name && d.name !== symbol ? `${symbol}, ${d.name}` : symbol;
    return d;
  };
  $("#graph-title").textContent = symbol;
  if (!$("#graph-box").open) {
    history.pushState({ screen: current, graph: true }, "");
    $("#graph-box").showModal(); // first, because a hidden graph has no width
  }
  $("#graph-place").replaceChildren(graph({ load, range: "1y", label: `Price of ${symbol}` }));
}

/** The name of a stock, as a button that opens its graph. */
const stock = (symbol, name = "") => el("button", { type: "button", className: "stock-name", textContent: symbol, title: name ? `${name}: show the graph` : "Show the graph", onclick: () => openGraph(symbol) });

// ---------- the loader on the computer ----------
let wasBusy = false;

/** Says what is being loaded, or that Kite wants a sign-in. When a load ends, the choices are renewed. */
async function askLoader() {
  if (document.hidden || $("#app").hidden) return;
  let s = { text: "", login: false, busy: false };
  try { s = await api("GET", "/loader"); } catch { /* the page works without it */ }
  $("#loader").textContent = s.text;
  $("#loader").hidden = !s.text || $("#app").hidden;
  $("#loader").classList.toggle("login", s.login);
  if (wasBusy && !s.busy) {
    await loadClasses();
    setTimeout(loadClasses, 65_000); // the screener keeps its copy of the prices for a minute
  }
  wasBusy = s.busy;
}
setInterval(askLoader, 10_000);

// ---------- live prices ----------
const liveCell = (symbol) => { const c = el("td", { className: "live", hidden: true }); c.dataset.symbol = symbol; return c; };

/** Fills the live cells on the page. Without fresh prices they stay hidden, so an old price never looks live. */
async function refreshLive() {
  const cells = [...document.querySelectorAll("#output .live")];
  if (document.hidden || $("#app").hidden || !cells.length) return;
  let quotes;
  try { quotes = new Map((await api("GET", "/quotes")).map((q) => [q.symbol, q])); } catch { quotes = new Map(); }
  const any = cells.some((c) => quotes.has(c.dataset.symbol));
  for (const c of cells) {
    c.hidden = !any;
    if (!c.dataset.symbol) continue;
    const q = quotes.get(c.dataset.symbol), change = q && (q.price / q.previous_close - 1) * 100;
    c.textContent = q ? `${number(q.price)} (${change > 0 ? "+" : ""}${number(change)}%)` : "–";
    c.title = q ? `at ${new Date(q.at).toLocaleTimeString("en-IN")}` : "";
  }
}
setInterval(refreshLive, 30_000);

// ---------- suggestions ----------
const signed = (v) => (v == null ? "–" : `${v > 0 ? "+" : ""}${number(v)}%`);

/** Asks for an explanation and shows it below the button. The suggestion itself stays as the rules made it. */
function explainer(r) {
  if (!me.language_model) return null;
  const button = el("button", { type: "button", className: "quiet", textContent: "Explain in plain words" });
  const place = el("div", { className: "explained" });
  button.onclick = () => busy(button, async () => {
    place.replaceChildren(el("p", { className: "note", textContent: "Reading the facts…" }));
    try {
      const { job_id } = await api("POST", "/advice/explain", { symbol: r.symbol }, { "idempotency-key": crypto.randomUUID() });
      place.replaceChildren(...explanation(await finished(job_id)));
    } catch (x) { place.replaceChildren(el("p", { className: "error", role: "alert", textContent: x.message })); }
  });
  return el("div", {}, button, place);
}

function explanation(job) {
  const a = job.result, t = a?.text;
  if (!t) return [el("p", { className: "warn", textContent: a?.reason ?? `No explanation this time (${a.fallbacks.join("; ")}). The reasons of the rules above still count.` })];
  return [el("p", { textContent: t.summary }),
    el("dl", {}, ...[["Speaks most for it", t.strongest_for], ["Speaks most against it", t.strongest_against], ["What the rules may misjudge (general knowledge of the model, not checked)", t.blind_spot]]
      .flatMap(([k, v]) => [el("dt", { textContent: k }), el("dd", { textContent: v })])),
    el("h4", { textContent: "Look up before you decide" }), el("ul", {}, ...t.check_first.map((c) => el("li", { textContent: c }))),
    el("p", { className: "note", textContent: a.disclaimer })];
}

/** Waits for a job of the agents. `progress` is called while it runs. */
async function finished(job_id, progress = () => {}) {
  for (let i = 0; i < 300; i++) {
    const job = await api("GET", `/research/${job_id}`);
    if (!["queued", "running"].includes(job.status)) return job;
    progress(job);
    await new Promise((r) => setTimeout(r, 1000));
  }
  throw new Error("The agents did not finish in time. Try again.");
}

function reasons(r) {
  const list = (title, items) => (items.length ? el("div", {}, el("h4", { textContent: title }), el("ul", {}, ...items.map((t) => el("li", { textContent: t })))) : null);
  return el("div", { className: "reasons" }, list("For", r.for), list("Against", r.against),
    r.not_known.length ? el("p", { className: "note", textContent: `Not judged, because the figures are missing: ${r.not_known.join(", ")}.` }) : null,
    r.news.length ? el("div", {}, el("h4", { textContent: "Headlines" }), el("ul", {}, ...r.news.map((n) => el("li", {},
      el("a", { href: n.url, target: "_blank", rel: "noopener noreferrer", textContent: n.title }), ` (${[new Date(n.published).toLocaleDateString("en-IN"), n.source, n.kind].filter(Boolean).join(", ")})`, n.flag ? el("strong", { className: "flag", textContent: " Read this" }) : null)))) : null,
    explainer(r));
}

const testRules = (symbols) => api("POST", "/advice/backtest/stocks", { symbols });

function adviceView(a, title) {
  const boxes = [];
  const articles = a.rows.map((r) => {
    const box = el("input", { type: "checkbox", ariaLabel: `Choose ${r.symbol}` });
    boxes.push([box, r]);
    return el("article", { className: "stock" },
      el("h3", {}, r.held ? null : box, stock(r.symbol, r.name), `: ${r.suggestion}`),
      el("p", { className: "note", textContent: `${r.name}${kind(r) ? ` (${kind(r)})` : ""}, ₹${number(r.price)}${r.live ? " now" : ` on ${a.as_of}`}. Balance of the rules: ${r.score} on a scale from −100 to 100.` }), reasons(r));
  });
  const test = el("button", { type: "button", className: "quiet", textContent: "Check these rules on the past" });
  test.onclick = () => busy(test, async () => output(...backtestView(await api("POST", "/advice/backtest"))));
  return [el("h2", { textContent: title }), ...a.notes.map((n) => el("p", { className: "warn", textContent: n })), spreadNote(a.rows), el("p", {}, test),
    ...(articles.length ? articles : [el("p", { className: "empty", textContent: "No stock to judge." })]),
    articles.length ? testTicked(() => boxes.filter(([b]) => b.checked).map(([, r]) => r), testRules, "Tick stocks to see how the price rules behind these suggestions worked on them in the past. Accounts and headlines cannot be tested.") : null,
    articles.length ? allocationForm(() => boxes.filter(([b]) => b.checked).map(([, r]) => ({ symbol: r.symbol, metrics: {} })), false) : null].filter(Boolean);
}

/** Everything you hold, with the ways out: a sale, or a stop-loss. */
function holdingsView(a) {
  if (!a.rows.length) return [el("h2", { textContent: "Holdings" }), el("p", { className: "empty", textContent: "No holdings with known prices. Run scripts/sync.sh, and add your stocks to data/universe.csv." })];
  const error = el("p", { className: "error", role: "alert" });
  const lines = a.rows.map((r) => ({ r,
    sell: el("input", { type: "number", min: 0, max: r.held.quantity, step: 1, value: 0, ariaLabel: `Shares of ${r.symbol} to sell` }),
    stop: el("input", { type: "checkbox", ariaLabel: `Stop-loss for ${r.symbol}` }),
    distance: el("input", { type: "number", min: 1, max: 50, step: 0.5, value: r.stop_pct ?? 10, ariaLabel: `Stop-loss of ${r.symbol}, percent below the price` }) }));
  const send = (kind, label, make) => {
    const button = el("button", { type: "button", textContent: label }), keys = {};
    button.onclick = () => busy(button, async () => {
      error.textContent = "";
      try {
        const chosen = make();
        if (!chosen.length) throw new Error(kind === "sell" ? "Enter the number of shares to sell." : "Tick a stop-loss first.");
        const wish = JSON.stringify(chosen); // the same wish sent twice is one plan, a changed one is new
        const p = await api("POST", "/order-plans", { kind, lines: chosen, price_buffer_pct: kind === "stop" ? 2 : 0.5 }, { "idempotency-key": (keys[wish] ??= crypto.randomUUID()) });
        output(...ordersView(await api("GET", "/order-plans"), p.id));
      } catch (x) { error.textContent = x.message; }
    });
    return button;
  };
  const taxCell = Object.fromEntries(a.rows.map((r) => [r.symbol, el("td", { textContent: "…" })])), taxOfSale = el("div", { className: "tax" });
  const wish = () => lines.filter((l) => Number(l.sell.value) > 0).map((l) => ({ symbol: l.r.symbol, quantity: Number(l.sell.value) }));
  api("POST", "/tax", { lines: a.rows.filter((r) => r.held.quantity > 0).map((r) => ({ symbol: r.symbol, quantity: r.held.quantity })) }).then((t) => {
    for (const x of t.lines) taxCell[x.symbol].textContent = taxRange(x);
  }).catch(() => { for (const c of Object.values(taxCell)) c.textContent = "–"; });
  const askTax = el("button", { type: "button", className: "quiet", textContent: "Tax of this sale" });
  askTax.onclick = () => busy(askTax, async () => {
    try {
      if (!wish().length) throw new Error("Enter the number of shares to sell.");
      taxOfSale.replaceChildren(...taxView(await api("POST", "/tax", { lines: wish() })));
    } catch (x) { taxOfSale.replaceChildren(el("p", { className: "error", role: "alert", textContent: x.message })); }
  });
  return [el("h2", { textContent: "Holdings" }), ...a.notes.map((n) => el("p", { className: "warn", textContent: n })),
    el("div", { className: "scroll" }, el("table", { className: "text holdings" },
      el("thead", {}, el("tr", {}, ...["Stock", "Shares", "Paid", "Price", "Gain", "Tax if sold now", "Of all", "Suggestion", "Sell shares", "Stop-loss, % below"].map((t) => el("th", { textContent: t })))),
      el("tbody", {}, ...lines.map(({ r, sell, stop, distance }) => el("tr", {}, el("td", {}, stock(r.symbol, r.name), kind(r) ? el("small", { textContent: kind(r) }) : null), el("td", { textContent: number(r.held.quantity) }),
        el("td", { textContent: `₹${number(r.held.average_price)}` }), el("td", { textContent: `₹${number(r.price)}` }), el("td", { textContent: signed(r.held.gain_pct) }), taxCell[r.symbol],
        el("td", { textContent: `${number(r.held.share_pct)}%` }), el("td", { textContent: r.suggestion }), el("td", {}, sell), el("td", {}, el("span", { className: "stop" }, stop, distance))))))),
    el("div", { className: "actions" },
      askTax, send("sell", "Send sale to order desk", wish),
      send("stop", "Send stop-losses to order desk", () => lines.filter((l) => l.stop.checked).map((l) => ({ symbol: l.r.symbol, quantity: Math.floor(l.r.held.quantity), stop_pct: Number(l.distance.value) })))),
    error, taxOfSale, ...whereTheMoneyIs(a.rows),
    testTicked(() => a.rows.slice(0, 20), testRules, a.rows.length > 20 ? "Tests the price rules on the first 20 of your holdings." : "Tests the price rules behind these suggestions on all your holdings.", "Test my holdings on the past"),
    el("p", { className: "note", textContent: "Nothing is sold yet. The order desk on your computer shows the plan again and asks you to confirm. The proposed stop-loss distance is three average daily ranges, between 5% and 20%." }),
    el("h2", { textContent: "Why" }), ...a.rows.map((r) => el("article", { className: "stock" }, el("h3", {}, stock(r.symbol, r.name), `: ${r.suggestion}`), reasons(r)))];
}

/** "₹4,210", or both cases if the day of the purchase is not known. */
const taxRange = (x) => (x.tax_if_long == null || x.tax_if_long === x.tax ? `₹${number(x.tax)}` : `₹${number(x.tax_if_long)} to ₹${number(x.tax)}`);

function taxView(t) {
  const unknown = t.lines.filter((x) => !x.dates_known), saved = t.tax < 0;
  const day = (d) => new Date(d).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });
  return [
    el("h3", { textContent: "Capital gains tax of this sale" }),
    el("p", {}, el("strong", { textContent: saved ? `This sale would lower your tax for ${t.year} by about ₹${number(-t.tax)}.` : `About ${taxRange(t)} for ${t.year}, on a gain of ₹${number(t.gain)}.` })),
    grid(["Stock", "Shares", "Gain", "Bought within 12 months", "Tax", "If you wait"], t.lines.map((x) => [stock(x.symbol), number(x.quantity), `₹${number(x.gain)}`,
      x.dates_known ? number(x.short_quantity) : "not known", taxRange(x), x.wait ? `₹${number(x.wait.saves)} less from ${day(x.wait.until)}, at the same price` : "–"])),
    unknown.length ? el("p", { className: "warn", textContent: `The day of the purchase is not known for ${unknown.map((x) => x.symbol).join(", ")}: the lower amount is for shares held longer than 12 months, the higher one for the others. ${t.trades_known ? "The imported trades do not add up to these holdings. Import all years; after a split or bonus they cannot match." : "Import your tradebook: scripts/import.sh trades FILE.csv."}` }) : null,
    el("p", { className: "note", textContent: `Rules: ${t.rules}. Gains made in ${t.year} so far, from your imported trades: ₹${number(t.made_this_year.short)} short-term, ₹${number(t.made_this_year.long)} long-term. Losses from earlier years are not known here. An estimate, not tax advice.` }),
  ].filter(Boolean);
}

/** How the value of the holdings is spread over sectors and sizes. */
function whereTheMoneyIs(rows) {
  if (!rows.some((r) => r.sector || r.size)) return [];
  const bars = (title, key) => {
    const sum = {};
    for (const r of rows) sum[r[key] || "not known"] = (sum[r[key] || "not known"] ?? 0) + r.held.share_pct;
    return el("div", {}, el("h3", { textContent: title }), el("dl", { className: "bars" }, ...Object.entries(sum).sort((a, b) => b[1] - a[1]).flatMap(([name, v]) => {
      const bar = el("span"); bar.style.width = `${Math.min(v, 100)}%`;
      return [el("dt", { textContent: name }), el("dd", {}, bar, `${number(v)}%`)];
    })));
  };
  return [el("div", { className: "row spread" }, bars("Your money by sector", "sector"), bars("Your money by size", "size"))];
}

// ---------- allocation and order plans ----------
function allocationForm(chosen, several) {
  const amount = el("input", { type: "number", min: 1, step: "any", required: true, placeholder: "50000" });
  const method = el("select", {}, new Option("the same amount for each", "equal"), new Option("more for calmer stocks", "calm"), ...(several ? [new Option("more for a better fit", "fit")] : []));
  const share = el("input", { type: "number", min: 1, max: 100, value: 25, required: true });
  const sector = el("input", { type: "number", min: 1, max: 100, value: 40, required: true });
  const buffer = el("input", { type: "number", min: 0, max: 5, step: 0.1, value: 0.5, required: true });
  const result = el("div");
  const form = el("form", { className: "allocate" }, el("h2", { textContent: "Prepare orders" }),
    el("p", { className: "note", textContent: "Tick stocks in the table, then divide an amount over them. This is arithmetic by the rule you choose." }),
    el("div", { className: "row" }, el("label", {}, "Amount, ₹ ", amount), el("label", {}, "Divide by ", method), el("label", {}, "Most for one stock, % ", share), el("label", {}, "Most for one sector, % ", sector), el("label", {}, "Limit above the price, % ", buffer)),
    el("button", { textContent: "Suggest allocation" }), result);
  form.onsubmit = (e) => {
    e.preventDefault();
    busy(e.submitter, async () => {
      result.replaceChildren();
      try {
        if (!chosen().length) throw new Error("Tick at least one stock in the table first.");
        const a = await api("POST", "/allocations", { picks: chosen().map((r) => ({ symbol: r.symbol, fit: r.metrics.fit ?? null })),
          amount: Number(amount.value), method: method.value, max_share_pct: Number(share.value), max_sector_pct: Number(sector.value), price_buffer_pct: Number(buffer.value) });
        result.replaceChildren(allocationView(a, Number(buffer.value)));
      } catch (x) { result.replaceChildren(el("p", { className: "error", role: "alert", textContent: x.message })); }
    });
  };
  return form;
}

function allocationView(a, buffer) {
  const inputs = a.lines.map((l) => [el("input", { type: "number", min: 0, step: 1, value: l.quantity, ariaLabel: `Shares of ${l.symbol}` }), l]);
  const values = a.lines.map(() => el("td")), total = el("p"), error = el("p", { className: "error", role: "alert" });
  const update = () => {
    let sum = 0;
    inputs.forEach(([i, l], n) => { const v = Number(i.value) * l.limit_price; sum += v; values[n].textContent = `₹${number(v)}`; });
    total.textContent = `At most ₹${number(sum)} of ₹${number(a.amount)}. Limits: ₹${number(Number(a.limits.order))} per order, ₹${number(Number(a.limits.plan))} per plan.`;
  };
  inputs.forEach(([i]) => (i.oninput = update));
  const send = el("button", { type: "button", textContent: "Send to order desk" });
  const key = crypto.randomUUID(); // one plan per suggestion, however often the button is pressed
  send.onclick = () => busy(send, async () => {
    error.textContent = "";
    try {
      const lines = inputs.filter(([i]) => Number(i.value) > 0).map(([i, l]) => ({ symbol: l.symbol, quantity: Number(i.value) }));
      if (!lines.length) throw new Error("Enter at least one share.");
      const p = await api("POST", "/order-plans", { lines, price_buffer_pct: buffer }, { "idempotency-key": key });
      output(...ordersView(await api("GET", "/order-plans"), p.id));
    } catch (x) { error.textContent = x.message; }
  });
  update();
  return el("div", {},
    el("div", { className: "scroll" }, el("table", { className: "text" }, el("thead", {}, el("tr", {}, ...["Stock", "Sector, size", "Price", "Limit price", "Shares", "At most", "Note"].map((t) => el("th", { textContent: t })))),
      el("tbody", {}, ...inputs.map(([i, l], n) => el("tr", {}, el("td", {}, stock(l.symbol, l.name)), el("td", { textContent: kind(l) || "–" }), el("td", { textContent: `₹${number(l.last_close)}` }),
        el("td", { textContent: `₹${number(l.limit_price)}` }), el("td", {}, i), values[n], el("td", { className: "note", textContent: l.note })))))),
    total, ...a.notes.map((n) => el("p", { className: "warn", textContent: n })), send,
    el("p", { className: "note", textContent: "Nothing is ordered yet. The order desk on your computer shows the plan again and asks you to confirm." }), error);
}

function ordersView(plans, fresh) {
  const views = plans.map((p) => {
    const cancel = el("button", { className: "quiet", textContent: "Cancel plan" });
    cancel.onclick = () => busy(cancel, async () => { await api("POST", `/order-plans/${p.id}/cancel`); redraw(...ordersView(await api("GET", "/order-plans"))); });
    return el("article", { className: "stock" },
      el("h3", { textContent: `${new Date(p.created_at).toLocaleString("en-IN")}: ${{ waiting: "waiting for the order desk", claimed: "used", cancelled: "cancelled", expired: "expired" }[p.status]}` }),
      el("p", { className: "note", textContent: { buy: `Buy for at most ₹${number(p.total)}`, sell: `Sell for at least ₹${number(p.total)}`, stop: "Stop-losses" }[p.kind] + `, prices of ${p.as_of}` }),
      grid(["Stock", "Shares", ...(p.kind === "stop" ? ["Trigger"] : []), "Limit", "State", "Number", "Message"], p.lines.map((l) => [l.symbol, l.quantity,
        ...(p.kind === "stop" ? [`₹${number(Number(l.trigger_price))}`] : []), `₹${number(Number(l.limit_price))}`, l.state, l.order_id, l.message])),
      p.status === "waiting" ? cancel : null);
  });
  return [el("h2", { textContent: "Order plans" }),
    fresh ? el("p", {}, "The plan is ready. Start the order desk in a terminal with ", el("code", { textContent: "scripts/desk.sh" }), ", review it there and confirm.") : null,
    ...(views.length ? views : [el("p", { className: "empty", textContent: "No plans yet. Tick stocks in a result to buy, or open Holdings to sell." })])];
}

/** The strategy before and after tax. `again` runs the test with another amount, because ₹1.25 lakh are free. */
function afterTaxView(b, again) {
  const t = b.after_tax;
  if (!t) return [];
  const row = (name, x) => [name, `₹${number(x.before.value)}`, signed(x.before.yearly_pct), `₹${number(x.after.value)}`, signed(x.after.yearly_pct)];
  const amount = el("input", { type: "number", min: 1000, step: "any", required: true, value: t.amount });
  const form = again && el("form", { className: "inline" }, el("label", {}, "Amount at the start, ₹ ", amount), el("button", { className: "quiet", textContent: "Calculate again" }));
  if (form) form.onsubmit = (e) => { e.preventDefault(); busy(e.submitter, async () => redraw(...backtestView(await again(Number(amount.value)), again))); };
  const behind = t.after.yearly_pct < t.held.after.yearly_pct;
  return [
    el("h3", { textContent: "After tax" }),
    el("p", {}, el("strong", { textContent: `₹${number(t.amount)} became ₹${number(t.after.value)} after ₹${number(t.tax)} of capital gains tax. ${behind ? "Simply holding the average stock left more." : "That is more than the average stock left."}` })),
    grid(["", "Before tax", "A year", "After tax", "A year"], [row("This strategy", t), row("The average stock, held all the time", t.held)]),
    t.sold_short_pct == null ? null : el("p", { textContent: `${number(t.sold_short_pct)}% of what was sold had been held for 12 months or less, so it was taxed at the higher rate.` }),
    form,
    t.years.length ? el("details", {}, el("summary", { textContent: "Gains and tax of each financial year" }),
      grid(["Year", "Short-term gains", "Long-term gains", "Tax"], t.years.map((y) => [y.year, `₹${number(y.short)}`, `₹${number(y.long)}`, `₹${number(y.tax)}`]))) : null,
    el("p", { className: "note", textContent: `Rules: ${t.rules}. Today's rates are used for all years. Losses reduce later gains. On the last day everything is sold.` }),
  ].filter(Boolean);
}

function backtestView(b, again) {
  const pct = (v) => (v == null ? "–" : `${v > 0 ? "+" : ""}${number(v)}%`);
  return [
    el("h2", { textContent: `Backtest: ${b.strategy_name}` }),
    el("p", {}, el("strong", { textContent: b.reading })),
    el("p", { textContent: `Over ${b.months} months, the screen found stocks in ${b.months_with_picks}. Its picks returned ${pct(b.average_monthly_excess_pct)} a month against the universe after costs, and were ahead in ${b.months_ahead_pct ?? "–"}% of those months (t = ${b.t_statistic ?? "–"}).` }),
    ...afterTaxView(b, again),
    el("ul", {}, ...b.caveats.map((c) => el("li", { className: "note", textContent: c }))),
    el("h3", { textContent: "Month by month, before tax" }),
    el("div", { className: "scroll" }, el("table", {},
      el("thead", {}, el("tr", {}, ...["Bought on", "Picks", "Picks return", "Universe return"].map((t) => el("th", { textContent: t })))),
      el("tbody", {}, ...b.periods.toReversed().map((p) => el("tr", {},
        ...[p.date, p.picks, pct(p.picks_return), pct(p.universe_return)].map((t) => el("td", { textContent: t }))))))),
  ];
}

function answerView(job) {
  const a = job.result;
  if (job.status !== "done") return [el("p", { className: "warn", textContent: a?.reason ?? "The question could not be answered." })];
  $("#as-of").textContent = `Prices as of ${a.screen.as_of}`;
  return [
    el("h2", { textContent: a.screen.strategy_name }),
    el("p", { className: "note", textContent: `Asked: ${job.question}` }),
    el("p", { textContent: a.summary }),
    el("p", { className: "note", textContent: a.why_this_strategy }),
    a.extra_conditions.length ? el("p", { className: "note", textContent: "Extra criteria: " + a.extra_conditions.map((c) => `${c.field} ${c.op} ${c.other ?? c.value ?? `${c.low} and ${c.high}`}`).join(", ") }) : null,
    ...a.stocks.map((s) => el("article", { className: "stock" },
      el("h3", {}, `${s.rank}. `, stock(s.symbol), " ", s.already_held ? el("span", { className: "held", textContent: "already in your holdings" }) : null),
      kind(s) ? el("p", { className: "note", textContent: kind(s) }) : null,
      s.suggestion ? el("p", {}, el("strong", { textContent: s.suggestion.suggestion }), ` (${s.suggestion.score} on a scale from −100 to 100)`) : null,
      el("p", { textContent: s.why_listed }),
      el("p", { className: "risk", textContent: s.watch_out }))),
    a.fallbacks.length ? el("p", { className: "note", textContent: `Written without the language model (${a.fallbacks.join("; ")}).` }) : null,
    el("p", { className: "note", textContent: a.disclaimer }),
  ].filter(Boolean);
}

const trail = (job) => el("ul", { className: "trail" }, ...job.messages.map((m) => el("li", { textContent: `${m.sender} → ${m.recipient}: ${m.kind}` })));

/** Sends a question. If the connection breaks, it is sent again with the same key, and the server
 *  recognises it: one click never pays for two answers. */
async function sendQuestion(question) {
  const key = { "idempotency-key": crypto.randomUUID() };
  for (let attempt = 1; ; attempt++) {
    try { return await api("POST", "/research", { question }, key); }
    catch (e) {
      if (attempt === 3 || (e.status && e.status < 500)) throw e;
      await new Promise((r) => setTimeout(r, attempt * 1000));
    }
  }
}

function grid(columns, rows) {
  return el("div", { className: "scroll" }, el("table", { className: "text" },
    el("thead", {}, el("tr", {}, ...columns.map((c) => el("th", { textContent: c })))),
    el("tbody", {}, ...rows.map((r) => el("tr", {}, ...r.map((c) => el("td", {}, c ?? "–")))))));
}

function systemView({ plugins, llm }) {
  const a = llm.answers, share = (n) => (a.questions ? `${n} of ${a.questions}` : "–");
  return [
    el("h2", { textContent: "Plug-ins" }),
    el("p", { className: "note", textContent: "Files in the plugins folder. Changes are picked up within about ten seconds." }),
    grid(["File", "State", "Provides", "Notes"], plugins.map((p) =>
      [p.file, p.state, p.provides.join(", "), [...p.problems, ...p.warnings].join("; ") || "–"])),
    el("h2", { textContent: `Agents, last ${llm.days} days` }),
    grid(["Questions", "Answered", "Refused", "Failed", "Used a fallback", "Text rejected by critic", "95% done within"],
      [[a.questions, a.answered, a.refused, a.failed, share(a.answered_with_fallback), share(a.text_rejected_by_critic),
        a.p95_seconds == null ? null : `${number(a.p95_seconds)} s`]]),
    el("h2", { textContent: "Language model calls" }),
    el("p", { className: llm.provider === "claude-plan" && !llm.claude_connected ? "warn" : "note", textContent: {
      stub: "Switched off. Everything runs with the fallbacks.",
      "claude-plan": llm.claude_connected ? `Your Claude subscription is connected. ${llm.claude_calls_today} of ${llm.claude_calls_per_day} calls used today.` : "Your Claude subscription is not connected. Start scripts/claude.sh on this computer.",
    }[llm.provider] ?? `Billed for each call. $${llm.spent_today_usd.toFixed(4)} spent today.` }),
    llm.calls.length
      ? grid(["Agent", "Model", "Prompt version", "Questions", "Answered from memory", "Failed", "Tokens in", "Tokens out", "Cost", "95% within"],
        llm.calls.map((c) => [c.agent, c.model, c.prompt_version, c.calls, c.remembered, c.failed, number(c.input_tokens), number(c.output_tokens),
          llm.provider === "claude-plan" ? "subscription" : `$${c.cost_usd.toFixed(4)}`, `${number(c.p95_ms / 1000)} s`]))
      : el("p", { className: "empty", textContent: "No calls yet." }),
  ];
}

// ---------- events ----------
$("#login-form").onsubmit = async (e) => {
  e.preventDefault();
  const error = e.target.querySelector(".error");
  error.textContent = "";
  try { await api("POST", "/login", Object.fromEntries(new FormData(e.target))); e.target.reset(); await load(); }
  catch (x) { error.textContent = x.message; }
};
$("#logout").onclick = async () => { await api("POST", "/logout"); show("login"); };
$("#system").onclick = (e) => busy(e.target, async () => output(...systemView(await api("GET", "/system"))));
$("#orders").onclick = (e) => busy(e.target, async () => output(...ordersView(await api("GET", "/order-plans"))));
$("#holdings").onclick = (e) => busy(e.target, async () => output(...holdingsView(await api("POST", "/advice", { scope: "holdings" }))));
$("#advice").onclick = (e) => busy(e.target, async () => output(...adviceView(await api("POST", "/advice", { scope: "best", min_turnover_cr: Number($("#turnover").value) }), "Best balance of the rules today")));
$("#add-part").onclick = () => addPart();
$("#add-rule").onclick = addRule;
$("#screen").onsubmit = (e) => {
  e.preventDefault();
  busy(e.submitter, async () => {
    const body = readForm();
    if ($("#rank").value) body.rank_by = $("#rank").value;
    const result = await api("POST", "/screens", body);
    output(heading(result), table(result, body));
  });
};
$("#backtest").onclick = (e) => busy(e.target, async () => {
  if (!$("#screen").reportValidity()) return;
  const form = readForm(), run = (amount) => api("POST", "/backtests", { ...form, amount });
  progress(el("p", { className: "empty", textContent: "Testing the screen on every past month…" }));
  output(...backtestView(await run(500_000), run));
});
const oneStock = () => {
  const symbol = $("#one-stock").value.trim().toUpperCase();
  if (!symbol) throw new Error("Enter the symbol of a stock, for example INFY.");
  return symbol;
};
$("#graph-one").onclick = (e) => busy(e.target, async () => openGraph(oneStock()));
$("#graph-close").onclick = () => $("#graph-box").close();
$("#graph-box").onclick = (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); }; // a click beside it
$("#graph-box").onclose = () => { $("#graph-place").replaceChildren(); if (history.state?.graph) history.back(); };
$("#test-one").onclick = (e) => busy(e.target, async () => {
  const symbol = oneStock();
  if (!$("#screen").reportValidity()) return;
  progress(el("p", { className: "empty", textContent: `Testing these settings on every past month of ${symbol}…` }));
  output(...stockTestView(await testStocks(readForm(), [symbol])));
});
$("#one-stock").onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); $("#graph-one").click(); } };
$("#save").onclick = (e) => busy(e.target, async () => {
  if (!$("#screen").reportValidity()) return;
  const form = readForm(), strategyParts = [{ strategy_id: form.strategy_id, params: form.params, weight: form.weight }, ...form.more];
  if (byId(form.strategy_id).custom) throw new Error("This strategy is saved already. Start from a strategy that comes from a file.");
  const name = prompt("Name of the new strategy");
  if (!name) return;
  const body = { name, parts: strategyParts, need: form.need ?? 1, rules: form.extra_rules };
  if ($("#rank").value) body.rank_by = $("#rank").value;
  const { id } = await api("POST", "/custom-strategies", body);
  $("#rules").replaceChildren();
  await load(id);
  output(el("p", { textContent: `Saved “${name}” with its strategies, settings and criteria. It is now in the strategy list.` }));
});
$("#delete").onclick = (e) => busy(e.target, async () => {
  const s = byId(parts()[0].querySelector(".strategy").value);
  if (!confirm(`Delete the strategy “${s.name}”?`)) return;
  await api("DELETE", `/custom-strategies/${s.id}`);
  await load();
});
$("#ask").onsubmit = (e) => {
  e.preventDefault();
  busy(e.submitter, async () => {
    const { job_id } = await sendQuestion($("#question").value);
    const job = await finished(job_id, (now) => progress(el("p", { className: "empty", textContent: "The agents are working…" }), trail(now)));
    output(...answerView(job), el("h2", { textContent: "Agent messages" }), trail(job));
  });
};

load().catch(() => show("login"));
```


### Back

Every result has a **← Back** button that stays in view while you scroll. The browser's own back button and the back gesture of a phone do the same. The screen before comes back as you left it, with its ticks and numbers. Back closes a graph first. After signing out, nothing can be brought back.

### Graphs

Click the name of a stock anywhere on the page, or enter a symbol under **One stock** and press **Graph**. Move the mouse or a finger over the graph, or use the arrow keys: a cross follows the line, and shows the time, the price, open, high, low, volume and the change since the start.

| Tab | One point is | The change is counted from |
|---|---|---|
| 1 day | 5 minutes | The close of the day before, the dotted line |
| 5 days | 5 minutes, trading days only | The close before the first of the five days |
| 1 month, 6 months, 1 year, 5 years | 1 day | The close at the start of the period |
| All time | 1 week, or 1 day below 1,500 days | The first price that Kite has |

- The daily sync brings the prices. While `scripts/live.sh` runs, the graphs of 1 and 5 days renew themselves every minute.
- Live prices are looked at every 30 seconds, so highs and lows of today can be missed. The sync after 16:00 replaces them with the real ones.
- NSE's closing price is an average of the last half hour. So the point at 15:30 can differ a little from the one before.
- Dividends are not part of the change.
- A stock younger than the period says so below the graph.
- There are graphs for all loaded stocks, not for indices such as NIFTY 50.

The points come from the market data service:

**`scout/marketdata/charts.py`**

```python
"""Prices for the graphs: from one day in steps of five minutes to the whole history.

`view` is plain arithmetic on lists, so that it can be tested without a database.
"""

import calendar
from datetime import date, datetime, timedelta
from datetime import time as clock
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from scout.common.contracts import ChartRange, MinuteBatch, Quote
from scout.common.db import Pool

IST = ZoneInfo("Asia/Kolkata")
OPENS, CLOSES = clock(9, 15), clock(15, 30)
KEEP_DAYS = 15
STEP = timedelta(minutes=5)
MONTHS: dict[str, int] = {"1m": 1, "6m": 6, "1y": 12, "5y": 60}
MANY_DAYS = 1500  # more points than that do not fit on a screen, so they are joined to weeks


class Bar(NamedTuple):
    at: date | datetime  # a trading day, or the start of five minutes in Indian time
    open: float
    high: float
    low: float
    close: float
    volume: int | None


def day_of(b: Bar) -> date:
    return b.at.date() if isinstance(b.at, datetime) else b.at


# ---------- storing ----------
async def put_minutes(pool: Pool, batch: MinuteBatch) -> int:
    """Replaces the prices of the days `first` to `last`. So prices that the live program put together
    disappear as soon as the real ones are there, also on a holiday on which there was no trading."""
    start = datetime.combine(batch.first, clock(0), IST)
    end = datetime.combine(batch.last + timedelta(days=1), clock(0), IST)
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            "delete from minutes where symbol = %s and ((at >= %s and at < %s) or at < %s)",
            (batch.symbol, start, end, end - timedelta(days=KEEP_DAYS)),
        )
        async with conn.cursor() as cur:
            await cur.executemany(
                """insert into minutes (symbol, at, open, high, low, close, volume, live)
                   values (%s, %s, %s, %s, %s, %s, %s, %s)""",
                [(batch.symbol, *b, not batch.complete) for b in batch.bars if start <= b[0] < end],
            )
    return len(batch.bars)


def five_minutes(at: datetime) -> datetime | None:
    """The start of the five minutes that a moment belongs to, or None outside trading hours."""
    local = at.astimezone(IST)
    if not OPENS <= local.time() <= clock(15, 35):
        return None
    start = local.replace(minute=local.minute // 5 * 5, second=0, microsecond=0)
    last = datetime.combine(local.date(), CLOSES, IST) - STEP
    return min(start, last)


async def add_live(pool: Pool, items: list[Quote]) -> int:
    """Joins live prices to steps of five minutes. Only prices of a market that moves count."""
    rows = [
        (q.symbol, at, *[q.price] * 4, q.symbol) for q in items if q.trading and (at := five_minutes(q.at))
    ]
    if not rows:
        return 0
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            """insert into minutes (symbol, at, open, high, low, close, live)
               select %s, %s, %s, %s, %s, %s, true where exists (select 1 from instruments where symbol = %s)
               on conflict (symbol, at) do update set high = greatest(minutes.high, excluded.high),
                 low = least(minutes.low, excluded.low), close = excluded.close
               where minutes.live""",
            rows,
        )
        return max(cur.rowcount, 0)


# ---------- reading ----------
async def chart(pool: Pool, symbol: str, span: ChartRange) -> dict[str, Any] | None:
    async with pool.connection() as conn:
        found = await (
            await conn.execute("select name from instruments where symbol = %s", (symbol,))
        ).fetchone()
        if not found:
            return None
        cur = await conn.execute(
            "select date as at, open, high, low, close, volume from candles where symbol = %s order by date",
            (symbol,),
        )
        days = [Bar(**r) for r in await cur.fetchall()]
        cur = await conn.execute(
            "select at, open, high, low, close, volume from minutes where symbol = %s order by at", (symbol,)
        )
        minutes = [Bar(**r | {"at": r["at"].astimezone(IST)}) for r in await cur.fetchall()]
    return {"symbol": symbol, "name": found["name"], **view(days, minutes, span)}


def join(bars: list[Bar], at: date | datetime) -> Bar:
    known = [b.volume for b in bars if b.volume is not None]
    return Bar(
        at, bars[0].open, max(b.high for b in bars), min(b.low for b in bars), bars[-1].close,
        sum(known) if len(known) == len(bars) else None,
    )  # fmt: skip


def group(bars: list[Bar], key: Any) -> list[list[Bar]]:
    out: list[list[Bar]] = []
    for b in bars:
        if out and key(out[-1][-1]) == key(b):
            out[-1].append(b)
        else:
            out.append([b])
    return out


def months_before(day: date, months: int) -> date:
    y, m = divmod(day.year * 12 + day.month - 1 - months, 12)
    return date(y, m + 1, min(day.day, calendar.monthrange(y, m + 1)[1]))


def view(days: list[Bar], minutes: list[Bar], span: ChartRange) -> dict[str, Any]:
    """The points of one graph, the price it started from, and the change over every period."""
    sessions = [g for g in group(minutes, day_of) if len(g) > 1]
    for g in sessions:  # today, and days that the daily sync has not brought yet
        if not days or day_of(g[0]) > day_of(days[-1]):
            days = [*days, join(g, day_of(g[0]))]
    parts = {s: period(days, sessions, s) for s in ("1d", "5d", *MONTHS, "all")}
    points, base = parts[span]
    price = days[-1].close if days else None
    columns: list[Any] = list(zip(*points, strict=True)) or [()] * 6
    return {
        "range": span,
        "as_of": days[-1].at if days else None,
        "price": price,
        "base": base,
        "unit": "minutes"
        if span in ("1d", "5d")
        else "week"
        if span == "all" and len(days) > MANY_DAYS
        else "day",
        "changes": {
            s: round((price / b - 1) * 100, 2) if b and price else None for s, (_, b) in parts.items()
        },
        # A stock may be younger than the period. Then the graph begins with its first day.
        "shorter": span in MONTHS
        and bool(days)
        and day_of(days[0]) > months_before(day_of(days[-1]), MONTHS[span]),
        "points": {
            "t": [f"{t:%Y-%m-%dT%H:%M}" if isinstance(t, datetime) else t.isoformat() for t in columns[0]],
            **{k: list(columns[i]) for i, k in enumerate("ohlcv", 1)},
        },
    }


def period(days: list[Bar], sessions: list[list[Bar]], span: str) -> tuple[list[Bar], float | None]:
    """The points of a period, and the price that its change is counted from."""
    if not days:
        return [], None
    if span in ("1d", "5d"):
        chosen = sessions[-1 if span == "1d" else -5 :]
        if not chosen:
            return [], None
        before = [d for d in days if day_of(d) < day_of(chosen[0][0])]
        base = before[-1].close if before else chosen[0][0].open
        return [b for g in chosen for b in finished(g, days)], base
    if span == "all":
        joined = [join(g, g[-1].at) for g in group(days, lambda b: b.at.isocalendar()[:2])]
        return (joined if len(days) > MANY_DAYS else days), days[0].close
    start = months_before(day_of(days[-1]), MONTHS[span])
    first = max((i for i, d in enumerate(days) if day_of(d) <= start), default=0)
    return days[first:], days[first].close


def finished(session: list[Bar], days: list[Bar]) -> list[Bar]:
    """NSE's closing price is an average of the last half hour, not the last trade. It gets a point of
    its own at 15:30, so that the graph ends at the price that every other page shows."""
    day = day_of(session[0])
    end = datetime.combine(day, CLOSES, IST)
    if session[-1].at != end - STEP:
        return session  # the day is not over
    close = {day_of(d): d.close for d in days}.get(day, session[-1].close)
    return [*session, Bar(end, close, close, close, close, None)]
```


The graph itself is one script without any library. The look follows what most price pages do; no code of others is in it.

**`scout/gateway/static/chart.js`**

```javascript
"use strict";
/* A price graph with a cursor, without any library.

   graph({ load, range })   with tabs: `load(range)` returns the data of one period, as GET /api/chart gives it
   graph({ data, marks })   one fixed graph: data = { t: [dates], c: [prices] }, marks = numbers of the points with a dot

   Move the mouse or a finger over the graph, or use the arrow keys. */
const RANGES = { "1d": "1 day", "5d": "5 days", "1m": "1 month", "6m": "6 months", "1y": "1 year", "5y": "5 years", all: "All time" };

function graph({ load, data, range = "1y", marks = [], label = "Price" }) {
  const HEIGHT = 300, TOP = 14, BOTTOM = 28, RIGHT = 74, MONTH = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(" ");
  const make = (tag, props = {}, ...children) => { const n = Object.assign(document.createElement(tag), props); n.append(...children); return n; };
  const svg = (tag, attributes = {}, text) => {
    const n = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attributes)) n.setAttribute(k, v);
    if (text != null) n.textContent = text;
    return n;
  };
  const money = (v) => v.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const change = (v) => `${v < 0 ? "▼ −" : "▲ +"}${Math.abs(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}%`;
  const mood = (v) => (v == null ? "" : v < 0 ? "down" : "up");
  // "2026-12-24T09:15" or "2026-12-24". Read as text, so that the time zone of the computer changes nothing.
  const part = (t) => ({ y: t.slice(0, 4), m: MONTH[Number(t.slice(5, 7)) - 1], d: String(Number(t.slice(8, 10))), time: t.slice(11, 16) });
  const when = (t) => { const p = part(t); return `${p.d} ${p.m} ${p.y}${p.time ? `, ${p.time}` : ""}`; };

  const now = make("p", { className: "graph-now" }), read = make("p", { className: "graph-read" }), note = make("p", { className: "note" });
  const plot = make("div", { className: "graph-plot", tabIndex: 0 }), tabs = make("div", { className: "graph-tabs" });
  const box = make("figure", { className: "graph" }, now, plot, read, tabs, note);
  plot.setAttribute("role", "img");
  read.setAttribute("role", "status"); // read aloud when the arrow keys move the cursor
  tabs.setAttribute("role", "tablist");
  tabs.setAttribute("aria-label", "Period");
  const known = new Map();
  let shown = null, at = null, cursor = null, x, y;

  // ---------- drawing ----------
  /** Round numbers for the price axis, at most `count`. */
  function steps(low, high, count) {
    const raw = (high - low) / count, power = 10 ** Math.floor(Math.log10(raw)), step = [1, 2, 2.5, 5, 10].map((f) => f * power).find((s) => s >= raw);
    return Array.from({ length: count + 2 }, (_, i) => (Math.ceil(low / step) + i) * step).filter((v) => v <= high);
  }

  /** Where the time axis gets a label: at each new hour, day, month or year, as far as there is room. */
  function dates(t, room) {
    const days = t.length < 40 ? "d" : null, hours = new Set(t.map((s) => s.slice(0, 10))).size === 1 && part(t[0]).time;
    const span = Number(t.at(-1).slice(0, 4)) - Number(t[0].slice(0, 4));
    const key = hours ? (s) => s.slice(11, 13) : part(t[0]).time || days ? (s) => s.slice(0, 10) : span > 2 ? (s) => s.slice(0, 4) : (s) => s.slice(0, 7);
    const text = (s) => { const p = part(s); return hours ? p.time : part(t[0]).time || days ? `${p.d} ${p.m}` : span > 2 ? p.y : p.m === "Jan" ? p.y : p.m; };
    const news = t.map((s, i) => i).filter((i) => i === 0 ? Boolean(part(t[0]).time) && !hours : key(t[i]) !== key(t[i - 1]));
    const skip = Math.max(1, Math.ceil(news.length / Math.max(1, Math.floor(room / 64))));
    return news.filter((_, n) => n % skip === 0).map((i) => [i, text(t[i])]);
  }

  function draw() {
    const width = Math.floor(plot.clientWidth);
    if (!shown || !width) return;
    const { t, c } = shown.points, right = width - RIGHT, bottom = HEIGHT - BOTTOM, oneDay = shown.range === "1d";
    const all = oneDay && shown.base ? [...c, shown.base] : c, pad = (Math.max(...all) - Math.min(...all)) * 0.07 || all[0] * 0.01;
    const low = Math.min(...all) - pad, high = Math.max(...all) + pad;
    const slots = oneDay ? Math.max(75, c.length - 1) : Math.max(1, c.length - 1); // a day that is not over leaves room for the rest
    x = (i) => 6 + (i / slots) * (right - 12);
    y = (v) => TOP + ((high - v) / (high - low)) * (bottom - TOP);
    const line = c.map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("L");
    const decimals = high - low < 5 ? 2 : high - low < 50 ? 1 : 0;
    const picture = svg("svg", { width, height: HEIGHT, viewBox: `0 0 ${width} ${HEIGHT}`, class: shown.mood });
    for (const v of steps(low, high, 5)) {
      picture.append(svg("line", { class: "grid", x1: 0, x2: right, y1: y(v), y2: y(v) }),
        svg("text", { x: right + 8, y: y(v) + 4 }, v.toLocaleString("en-IN", { minimumFractionDigits: decimals, maximumFractionDigits: decimals })));
    }
    for (const [i, text] of dates(t, right)) {
      picture.append(svg("text", { x: Math.min(Math.max(x(i), 18), right - 18), y: HEIGHT - 8, "text-anchor": "middle" }, text));
    }
    picture.append(svg("path", { class: "area", d: `M${x(0)},${bottom}L${line}L${x(c.length - 1)},${bottom}Z` }), svg("path", { class: "line", d: `M${line}` }));
    if (oneDay && shown.base) picture.append(svg("line", { class: "base", x1: 0, x2: right, y1: y(shown.base), y2: y(shown.base) }));
    for (const i of marks) picture.append(svg("circle", { class: "mark", cx: x(i), cy: y(c[i]), r: 5 }));
    cursor = svg("g", { class: "cursor", visibility: "hidden" });
    const [down, across, dot] = [svg("line", { y1: TOP, y2: bottom }), svg("line", { x1: 0, x2: right }), svg("circle", { r: 5 })];
    const tag = () => [svg("rect", { rx: 3, height: 22 }), svg("text", { class: "tag" })], [priceBox, priceText] = tag(), [timeBox, timeText] = tag();
    cursor.append(down, across, dot, priceBox, priceText, timeBox, timeText);
    const place = (node, values) => { for (const [k, v] of Object.entries(values)) node.setAttribute(k, v); };
    cursor.move = (i) => {
      const px = x(i), py = y(c[i]), time = when(t[i]), wide = time.length * 7 + 14, from = Math.min(Math.max(px - wide / 2, 0), right - wide);
      place(down, { x1: px, x2: px }); place(across, { y1: py, y2: py }); place(dot, { cx: px, cy: py });
      place(priceBox, { x: right + 2, y: py - 11, width: RIGHT - 2 }); place(priceText, { x: right + 8, y: py + 4 });
      place(timeBox, { x: from, y: bottom + 3, width: wide }); place(timeText, { x: from + 7, y: bottom + 18 });
      priceText.textContent = money(c[i]); timeText.textContent = time;
      cursor.setAttribute("visibility", "visible");
    };
    picture.append(cursor);
    plot.replaceChildren(picture);
    point(at);
  }

  // ---------- cursor ----------
  function point(i) {
    at = i;
    if (!shown) return;
    const { t, o, h, l, c, v } = shown.points;
    if (i == null) {
      cursor?.setAttribute("visibility", "hidden");
      const top = Math.max(...(h?.length ? h : c)), bottom = Math.min(...(l?.length ? l : c));
      read.textContent = `Highest ₹${money(top)}, lowest ₹${money(bottom)} in this period`;
      return;
    }
    cursor?.move(i);
    const facts = o ? [`open ${money(o[i])}`, `high ${money(h[i])}`, `low ${money(l[i])}`, `close ${money(c[i])}`] : [`₹${money(c[i])}`];
    if (v?.[i]) facts.push(`volume ${v[i].toLocaleString("en-IN", { notation: "compact", maximumFractionDigits: 1 })}`);
    if (shown.base) facts.push(`${change((c[i] / shown.base - 1) * 100)} since the start`);
    if (marks.includes(i)) facts.push("matched");
    read.textContent = `${shown.unit === "week" ? "Week to " : ""}${when(t[i])}: ${facts.join(", ")}`;
  }
  const nearest = (e) => {
    const n = shown.points.c.length, step = n > 1 ? x(1) - x(0) : 1;
    return Math.min(n - 1, Math.max(0, Math.round((e.clientX - plot.getBoundingClientRect().left - x(0)) / step)));
  };
  plot.onpointermove = plot.onpointerdown = (e) => { if (shown && x) point(nearest(e)); };
  plot.onpointerleave = (e) => { if (e.pointerType === "mouse") point(null); }; // a finger leaves its mark, to be read
  plot.onblur = () => point(null);
  plot.onkeydown = (e) => {
    if (!shown) return;
    const last = shown.points.c.length - 1, from = at ?? last + 1;
    const to = { ArrowLeft: from - 1, ArrowRight: from + 1, PageUp: from - 10, PageDown: from + 10, Home: 0, End: last }[e.key];
    if (to != null) { e.preventDefault(); point(Math.min(last, Math.max(0, to))); }
    if (e.key === "Escape" && at != null) { e.stopPropagation(); e.preventDefault(); point(null); }
  };

  // ---------- periods ----------
  function show(d) {
    const points = d.points ?? d, { c } = points, moved = d.changes ? d.changes[d.range] : (c.at(-1) / c[0] - 1) * 100;
    at = null;
    if (!c.length) {
      shown = null;
      plot.replaceChildren(make("p", { className: "empty", textContent: "No prices within the day yet. They come with the next scripts/sync.sh." }));
      now.textContent = read.textContent = note.textContent = "";
    } else {
      shown = { ...d, points, base: d.base ?? c[0], mood: mood(moved) };
      now.replaceChildren(make("strong", { textContent: `₹${money(d.price ?? c.at(-1))}` }), " ", make("span", { className: mood(moved), textContent: change(moved) }),
        ` ${d.range === "all" ? "since the first price" : d.range ? `in ${RANGES[d.range]}` : `since ${when(points.t[0])}`}`);
      note.textContent = d.shorter ? `The prices begin on ${when(points.t[0])}, so this is less than ${RANGES[d.range]}.`
        : d.range === "1d" ? "The dotted line is the closing price of the day before." : "";
      draw();
      plot.setAttribute("aria-label", `${label}, ${when(points.t[0])} to ${when(points.t.at(-1))}. ${read.textContent} Use the arrow keys to read single prices.`);
    }
    for (const b of tabs.children) {
      const v = d.changes?.[b.dataset.range];
      b.setAttribute("aria-selected", b.dataset.range === d.range);
      b.tabIndex = b.dataset.range === d.range ? 0 : -1;
      b.lastChild.textContent = v == null ? "–" : change(v).slice(2);
      b.lastChild.className = mood(v);
    }
  }
  async function choose(r, again = false) {
    range = r;
    try {
      if (again || !known.has(r)) { box.setAttribute("aria-busy", "true"); known.set(r, await load(r)); }
      if (range === r) { const keep = again ? at : null; show(known.get(r)); if (keep != null && shown) point(Math.min(keep, shown.points.c.length - 1)); }
    } catch (e) {
      if (range === r && !again) { shown = null; plot.replaceChildren(make("p", { className: "error", textContent: e.message })); now.textContent = read.textContent = note.textContent = ""; }
    } finally { if (range === r) box.removeAttribute("aria-busy"); }
  }

  if (load) {
    for (const [r, name] of Object.entries(RANGES)) {
      const b = make("button", { type: "button", onclick: () => choose(r) }, make("span", { textContent: name }), make("small", { textContent: "–" }));
      b.dataset.range = r;
      b.setAttribute("role", "tab");
      tabs.append(b);
    }
    tabs.onkeydown = (e) => {
      const all = [...tabs.children], next = all.indexOf(document.activeElement) + { ArrowLeft: -1, ArrowRight: 1 }[e.key];
      if (all[next]) { all[next].focus(); all[next].click(); }
    };
    choose(range);
    // Prices within the day can still move. Nobody looks at a graph that has left the page.
    const timer = setInterval(() => {
      if (!box.isConnected) clearInterval(timer);
      else if (!document.hidden && ["1d", "5d"].includes(range)) choose(range, true);
    }, 60_000);
  } else {
    tabs.remove();
    show(data);
  }
  new ResizeObserver(draw).observe(plot);
  return box;
}
```


**`tests/unit/test_charts.py`**

```python
"""The arithmetic of the graphs, without a database."""

from datetime import date, datetime, timedelta

import pytest

from scout.common.contracts import MinuteBatch
from scout.marketdata.charts import IST, Bar, five_minutes, months_before, view
from scout_sdk.sample import demo_candles, demo_minutes

END = date(2026, 12, 24)


def days(count=2000, end=END, price=lambda n: 100.0 + n):
    """One bar for each calendar day. The last closes at price(count - 1)."""
    return [
        Bar(end - timedelta(days=count - 1 - n), price(n), price(n) + 1, price(n) - 1, price(n), 10)
        for n in range(count)
    ]


def minutes(day, prices, start=(9, 15)):
    first = datetime(day.year, day.month, day.day, *start, tzinfo=IST)
    return [Bar(first + timedelta(minutes=5 * n), p, p + 1, p - 1, p, 5) for n, p in enumerate(prices)]


@pytest.mark.parametrize(
    ("day", "months", "expected"),
    [
        ("2026-12-24", 1, "2026-11-24"),
        ("2026-03-31", 1, "2026-02-28"),
        ("2024-03-31", 1, "2024-02-29"),
        ("2026-01-15", 60, "2021-01-15"),
        ("2026-06-30", 6, "2025-12-30"),
    ],
)
def test_months_before(day, months, expected):
    assert months_before(date.fromisoformat(day), months) == date.fromisoformat(expected)


def test_the_change_counts_from_the_price_at_the_start():
    v = view(days(), [], "1m")
    assert v["points"]["t"][0] == "2026-11-24" and v["points"]["t"][-1] == "2026-12-24"
    first, last = v["points"]["c"][0], v["points"]["c"][-1]
    assert (
        v["base"] == first and v["changes"]["1m"] == round((last / first - 1) * 100, 2) and not v["shorter"]
    )


def test_a_period_that_starts_on_a_holiday_uses_the_last_price_before_it():
    bars = [b for b in days() if b.at != date(2026, 11, 24)]
    assert view(bars, [], "1m")["points"]["t"][0] == "2026-11-23"


def test_a_young_stock_says_that_the_period_is_shorter():
    v = view(days(100), [], "1y")
    assert v["shorter"] and v["base"] == 100 and len(v["points"]["t"]) == 100
    assert not view(days(100), [], "all")["shorter"]


def test_a_long_history_is_joined_to_weeks_without_losing_extremes():
    bars = days(3000)
    bars[1000] = bars[1000]._replace(high=9999.0)
    v = view(bars, [], "all")
    assert v["unit"] == "week" and len(v["points"]["t"]) < 450 and max(v["points"]["h"]) == 9999
    assert v["points"]["c"][-1] == bars[-1].close and sum(v["points"]["v"]) == 30_000
    assert view(days(1000), [], "all")["unit"] == "day"


def test_one_day_is_compared_with_the_close_before():
    yesterday, today = END - timedelta(days=1), END
    bars = minutes(yesterday, [50] * 75) + minutes(today, [110] * 75)
    v = view(days(), bars, "1d")
    assert v["points"]["t"][0] == "2026-12-24T09:15" and v["base"] == days()[-2].close
    # The official closing price of the day stands at 15:30, whatever the last trade was.
    assert (
        v["points"]["t"][-1] == "2026-12-24T15:30" and v["points"]["c"][-1] == days()[-1].close == v["price"]
    )
    assert v["changes"]["1d"] == round((v["price"] / v["base"] - 1) * 100, 2)


def test_five_days_are_trading_days():
    bars = [b for n in (9, 8, 7, 3, 2, 1, 0) for b in minutes(END - timedelta(days=n), [100, 101])]
    v = view(days(), bars, "5d")
    assert sorted({t[:10] for t in v["points"]["t"]}) == [
        "2026-12-17",
        "2026-12-21",
        "2026-12-22",
        "2026-12-23",
        "2026-12-24",
    ]
    assert v["base"] == next(d.close for d in days() if d.at == date(2026, 12, 16))


def test_today_joins_the_daily_graphs_before_the_evening_sync():
    known = days(end=END - timedelta(days=1))
    v = view(known, minutes(END, [200, 190, 215]), "1m")
    assert v["points"]["t"][-1] == "2026-12-24" and v["price"] == 215
    assert (v["points"]["o"][-1], v["points"]["h"][-1], v["points"]["l"][-1]) == (200, 216, 189)
    assert (
        view(known, minutes(END, [200, 190, 215]), "1d")["points"]["t"][-1] == "2026-12-24T09:25"
    )  # still open


def test_without_prices_nothing_breaks():
    v = view([], [], "1y")
    assert v["points"]["t"] == [] and v["price"] is None and set(v["changes"].values()) == {None}
    v = view(days(), [], "1d")
    assert v["points"]["c"] == [] and v["changes"]["1d"] is None and v["changes"]["1y"] is not None


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        ("09:14", None),
        ("09:15", "09:15"),
        ("11:03", "11:00"),
        ("15:29", "15:25"),
        ("15:30", "15:25"),
        ("16:00", None),
    ],
)
def test_live_prices_belong_to_five_minutes(moment, expected):
    at = datetime.fromisoformat(f"2026-12-24T{moment}:20+05:30")
    got = five_minutes(at)
    assert (got and f"{got:%H:%M}") == expected


def test_a_time_without_zone_is_refused():
    row = ("2026-12-24T09:15:00", 1, 1, 1, 1, 1)
    with pytest.raises(ValueError, match="timezone"):
        MinuteBatch(symbol="A", first=END, last=END, bars=[row])


def test_invented_minutes_fit_the_invented_days():
    candles = demo_candles(3, END, 30)
    bars = demo_minutes(candles)
    assert len(bars) == 375 and MinuteBatch(symbol="A", first=candles[-5][0], last=END, bars=bars)
    _, o, h, lo, c, _ = candles[-1]
    assert (
        bars[-75][1] == o
        and bars[-1][4] == c
        and max(b[2] for b in bars[-75:]) <= h
        and min(b[3] for b in bars[-75:]) >= lo
    )
```


## 5. The routes

| Route | Purpose |
|---|---|
| `GET /api/me` | Your name, role and permissions |
| `POST /api/login`, `POST /api/logout` | Session |
| `GET /api/strategies`, `GET /api/fields` | What is available |
| `POST /api/screens` | Run one or several strategies |
| `POST /api/custom-strategies`, `DELETE /api/custom-strategies/{id}` | Your saved combinations and criteria |
| `POST /api/backtests` | Test a strategy on the past |
| `GET /api/chart/{symbol}?range=1y` | The points of a graph: `1d`, `5d`, `1m`, `6m`, `1y`, `5y`, `all` |
| `POST /api/backtests/stocks` | Test it on up to 20 chosen stocks |
| `POST /api/research`, `GET /api/research/{id}` | Ask the agents, fetch the answer |
| `GET /api/holdings` | Holdings from the last sync, admin only |
| `GET /api/system` | State of the plug-ins and the language model, admin only |
| `GET /api/quotes` | Live prices of the last ten minutes |
| `POST /api/advice`, `POST /api/advice/backtest` | Suggestions, and a test of their price rules on the past; admin only |
| `POST /api/advice/backtest/stocks` | The same test on chosen stocks; admin only |
| `POST /api/advice/explain` | One suggestion in plain words, as a job like a question; admin only |
| `GET /api/loader` | What the loader is doing, or that Kite wants a sign-in |
| `GET /api/classes` | Sectors and sizes of your stocks, with their number |
| `POST /api/tax` | Capital gains tax of a sale that you consider, admin only |
| `POST /api/allocations` | Suggest how to divide an amount, admin only |
| `POST /api/order-plans`, `GET /api/order-plans`, `POST /api/order-plans/{id}/cancel` | Plans to buy, sell or set stop-losses, admin only |
| `/api/ingest/…` | For the collector |
| `/api/desk/…` | For the order desk |
| `/api/claude/…` | For `scripts/claude.sh` |

From a script, once the system runs:

```bash
curl -s -c cookies.txt http://localhost:8080/api/login -H 'content-type: application/json' \
  -d "$(jq -n --arg p "$(read -rsp 'Password: ' x; echo "$x")" '{username:"admin",password:$p}')"

curl -s -b cookies.txt http://localhost:8080/api/screens -H 'content-type: application/json' \
  -H 'x-requested-with: stock-scout' -d '{"strategy_id":"below_200dma_and_ath"}' | jq '.rows[:3]'

rm cookies.txt
```

## Checkpoint

**`tests/unit/test_gateway_security.py`**

```python
import jwt
import pytest
from fakeredis import FakeAsyncRedis
from redis.exceptions import ConnectionError

from scout.gateway.security import allow, hash_password, issue_token, read_token, verify_password

SECRET = "s" * 40


def test_password_hash():
    h = hash_password("correct horse battery")
    assert verify_password("correct horse battery", h) and not verify_password("wrong", h)
    assert "$" not in h and h != hash_password("correct horse battery")
    assert not verify_password("x", "garbage")


def test_token_round_trip_and_forgeries():
    assert read_token(issue_token("a", SECRET, 5), SECRET) == "a"
    assert read_token(issue_token("a", SECRET, -1), SECRET) is None  # expired
    assert read_token(issue_token("a", "t" * 40, 5), SECRET) is None  # other key
    unsigned = jwt.encode({"sub": "a", "aud": "stock-scout", "exp": 9_999_999_999}, "", algorithm="none")
    assert read_token(unsigned, SECRET) is None


async def test_rate_limit_counts_and_expires():
    r = FakeAsyncRedis()
    assert [await allow(r, "k", 2, 60, if_down=True) for _ in range(3)] == [True, True, False]
    assert 0 < await r.ttl("rate:k:60") <= 60


@pytest.mark.parametrize("if_down", [True, False])
async def test_rate_limit_without_redis(if_down):
    class Down:
        def pipeline(self, **_):
            raise ConnectionError

    assert await allow(Down(), "k", 1, 60, if_down=if_down) is if_down
```


**`tests/unit/test_permissions.py`**

```python
import os

import pytest

os.environ |= {
    "SCOUT_PASSWORD_HASH": "x",
    "SESSION_SECRET": "s" * 40,
    "INGEST_KEY": "k" * 30,
    "DATABASE_URL": "postgresql://unused",
    "DESK_KEY": "d" * 30,
    "BRIDGE_KEY": "b" * 30,
}

from scout.gateway.app import P, api, app, bridge, desk, ingest  # noqa: E402
from scout.gateway.permissions import ROLES  # noqa: E402

# The whole policy in one place. A change to the permissions must change this table as well.
EXPECTED = {
    "GET /api/me": None,  # any signed-in person
    "GET /api/strategies": P.SCREENS_RUN,
    "GET /api/fields": P.SCREENS_RUN,
    "POST /api/screens": P.SCREENS_RUN,
    "POST /api/custom-strategies": P.STRATEGIES_WRITE,
    "DELETE /api/custom-strategies/{strategy_id}": P.STRATEGIES_WRITE,
    "POST /api/backtests": P.BACKTESTS_RUN,
    "POST /api/backtests/stocks": P.BACKTESTS_RUN,
    "POST /api/research": P.RESEARCH_ASK,
    "GET /api/research/{job_id}": P.RESEARCH_ASK,
    "GET /api/holdings": P.HOLDINGS_READ,
    "GET /api/system": P.SYSTEM_READ,
    "GET /api/quotes": P.SCREENS_RUN,
    "GET /api/chart/{symbol}": P.SCREENS_RUN,
    "GET /api/classes": P.SCREENS_RUN,
    "GET /api/loader": P.SCREENS_RUN,
    "POST /api/tax": P.ORDERS_PLAN,
    "POST /api/advice": P.ADVICE_READ,
    "POST /api/advice/explain": P.ADVICE_READ,
    "POST /api/advice/backtest": P.ADVICE_READ,
    "POST /api/advice/backtest/stocks": P.ADVICE_READ,
    "POST /api/allocations": P.ORDERS_PLAN,
    "POST /api/order-plans": P.ORDERS_PLAN,
    "GET /api/order-plans": P.ORDERS_PLAN,
    "POST /api/order-plans/{plan_id}/cancel": P.ORDERS_PLAN,
}


def test_every_route_names_the_expected_permission():
    found = {}
    for r in api.routes:
        needed = [d.dependency.permission for d in r.dependencies if hasattr(d.dependency, "permission")]
        assert len(needed) <= 1
        found[f"{next(iter(r.methods))} {r.path}"] = needed[0] if needed else None
    assert found == EXPECTED


def test_nothing_else_is_reachable():
    known = {r.path for r in api.routes} | {r.path for r in ingest.routes} | {r.path for r in desk.routes}
    known |= {r.path for r in bridge.routes}
    known |= {"/", "/static/{name}", "/api/login", "/api/logout", "/healthz", "/readyz", "/metrics"}
    assert {path for path in _paths(app.routes)} <= known


def _paths(routes):
    for r in routes:
        inner = getattr(r, "routes", None) or getattr(getattr(r, "original_router", None), "routes", None)
        if inner:
            yield from _paths(inner)
        else:
            yield r.path


@pytest.mark.parametrize(
    ("role", "forbidden"),
    [
        (
            "viewer",
            {
                P.RESEARCH_ASK,
                P.ORDERS_PLAN,
                P.ADVICE_READ,
                P.HOLDINGS_READ,
                P.SYSTEM_READ,
                P.STRATEGIES_WRITE,
                P.BACKTESTS_RUN,
            },
        ),
        ("analyst", {P.ORDERS_PLAN, P.ADVICE_READ, P.HOLDINGS_READ, P.SYSTEM_READ, P.RESEARCH_READ_ALL}),
        ("admin", set()),
    ],
)
def test_roles(role, forbidden):
    assert set(P) - ROLES[role] == forbidden | ({P.RESEARCH_READ_ALL} if role == "viewer" else set())
```


**`tests/integration/test_users.py`**

```python
"""Users against a real Postgres."""

import asyncio

import psycopg
import pytest

from scout.common.db import make_pool
from scout.gateway import users as users_module
from scout.gateway.users import Users

pytestmark = pytest.mark.integration


async def test_first_admin_and_quick_lockout(url, monkeypatch):
    async with make_pool(url("gateway")) as pool:
        users = Users(pool)
        await asyncio.gather(*(users.ensure_first_admin("owner", "hash") for _ in range(4)))
        await users.ensure_first_admin("intruder", "hash")  # somebody exists already
        assert (await users.get("owner")).role == "admin" and await users.get("intruder") is None
        with psycopg.connect(url("gateway")) as c:
            c.execute("update users set disabled = true where username = 'owner'")
        assert await users.get("owner")  # from the cache, for at most 30 seconds
        monkeypatch.setattr(users_module, "CACHE_SECONDS", 0)
        assert await users.get("owner") is None
```


```bash
.venv/bin/python -m pytest -q tests/unit/test_gateway_security.py tests/unit/test_permissions.py
```
