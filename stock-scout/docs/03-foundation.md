# 03 Shared foundation

Every service needs the same things: settings, logs, health checks, protection against slow neighbours, and database access. They live in `scout/common`, so each problem is solved once.

## 1. Settings

**`scout/common/config.py`**

```python
"""Settings shared by every service. Values come from environment variables only."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class CommonSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "local"
    log_level: str = "INFO"
    # Shared secret that proves a call came from inside the system.
    internal_token: str = Field(min_length=24)
    database_url: str = ""
    plugins_dir: str = "plugins"
    plugins_check_seconds: float = 10
    redis_url: str = "redis://localhost:6379/0"
    marketdata_url: str = "http://localhost:8001"
    screener_url: str = "http://localhost:8002"
    agents_url: str = "http://localhost:8003"
    orders_url: str = "http://localhost:8004"
```


Settings come from environment variables only. A missing or short secret stops a service at the start, instead of causing trouble later.

## 2. The app factory

**`scout/common/service.py`**

```python
"""App factory: every service gets the same logging, metrics, health checks and internal auth."""

import hmac
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import structlog
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

from scout.common.resilience import CircuitOpenError, UpstreamError

REQUESTS = Counter("http_requests_total", "Requests", ["service", "method", "route", "status"])
LATENCY = Histogram("http_request_seconds", "Latency", ["service", "route"])


def configure_logging(service: str, level: str = "INFO") -> None:
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelNamesMapping()[level]),
        cache_logger_on_first_use=False,
    )
    structlog.contextvars.bind_contextvars(service=service)


def require_internal(expected: str) -> Callable[..., Awaitable[None]]:
    """Dependency that rejects callers without the shared internal token."""

    async def check(x_internal_token: str = Header(default="")) -> None:
        if not hmac.compare_digest(x_internal_token.encode(), expected.encode()):
            raise HTTPException(401, "internal token required")

    return check


def create_app(
    service: str,
    *,
    lifespan: Any = None,
    ready: Callable[[], Awaitable[None]] | None = None,
    log_level: str = "INFO",
) -> FastAPI:
    configure_logging(service, log_level)
    log = structlog.get_logger()
    # Interactive API docs are off by default: they would describe the internal API to anyone.
    app = FastAPI(title=service, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def observe(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        structlog.contextvars.bind_contextvars(request_id=request_id, service=service)
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["x-request-id"] = request_id
            return response
        finally:
            route = getattr(request.scope.get("route"), "path", "unmatched")
            seconds = time.perf_counter() - start
            REQUESTS.labels(service, request.method, route, status).inc()
            LATENCY.labels(service, route).observe(seconds)
            if route not in ("/healthz", "/readyz", "/metrics"):
                log.info(
                    "request", method=request.method, route=route, status=status, ms=round(seconds * 1000)
                )

    @app.exception_handler(CircuitOpenError)
    async def circuit_open(_: Request, exc: CircuitOpenError) -> JSONResponse:
        return JSONResponse(
            {"detail": f"{exc.name} is temporarily unavailable"},
            status_code=503,
            headers={"Retry-After": str(max(1, round(exc.retry_after)))},
        )

    @app.exception_handler(UpstreamError)
    async def upstream(_: Request, exc: UpstreamError) -> JSONResponse:
        # A 4xx from upstream is the caller's problem and is passed on; anything else is a bad gateway.
        code = exc.status if exc.status and 400 <= exc.status < 500 else 502
        return JSONResponse({"detail": exc.detail}, status_code=code)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        """Liveness: the process answers. Never checks dependencies."""
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        """Readiness: dependencies answer, so the load balancer may send traffic."""
        try:
            if ready:
                await ready()
        except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
            log.warning("not_ready", error=type(exc).__name__)
            return JSONResponse({"status": "not ready"}, status_code=503)
        return JSONResponse({"status": "ready"})

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app
```


- `/healthz` says that the process runs. `/readyz` says that its database answers too. Docker sends traffic only to a service that is ready.
- One **request ID** travels through all services. Search the logs for it to follow a single request.
- Metric labels use the route pattern (`/v1/research/{job_id}`), not the address. Otherwise every job would create a new time series.

## 3. Circuit breaker, retry, rate limiter

If a neighbour is down, waiting for it on every request makes you slow too. A circuit breaker notices repeated failures and stops asking for a while.

```mermaid
stateDiagram-v2
  [*] --> Closed
  Closed --> Open: 5 failures in a row
  Open --> HalfOpen: after 30 seconds
  HalfOpen --> Closed: the one test call works
  HalfOpen --> Open: it fails
```

**`scout/common/resilience.py`**

```python
"""Circuit breaker, retry with jitter, rate limiter, and an HTTP client that combines them."""

import asyncio
import random
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import structlog
from prometheus_client import Gauge

BREAKER_STATE = Gauge("circuit_breaker_state", "0 closed, 1 half-open, 2 open", ["name"])
RETRYABLE_STATUS = {429, 502, 503, 504}


class CircuitOpenError(Exception):
    def __init__(self, name: str, retry_after: float) -> None:
        super().__init__(f"circuit '{name}' is open")
        self.name, self.retry_after = name, retry_after


class UpstreamError(Exception):
    def __init__(self, service: str, status: int | None, detail: Any) -> None:
        super().__init__(f"{service} failed ({status}): {detail}")
        self.service, self.status, self.detail = service, status, detail


class CircuitBreaker:
    """closed -> open after `failure_threshold` consecutive failures.
    open -> half-open after `reset_seconds`. half-open lets ONE probe through:
    success closes the circuit, failure opens it again."""

    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        reset_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name, self.failure_threshold, self.reset_seconds = name, failure_threshold, reset_seconds
        self._clock, self._lock = clock, threading.Lock()
        self._failures, self._opened_at, self._probing = 0, 0.0, False
        self._state = "closed"
        self._publish()

    @property
    def state(self) -> str:
        return self._state

    def _publish(self) -> None:
        BREAKER_STATE.labels(self.name).set({"closed": 0, "half-open": 1, "open": 2}[self._state])

    def before_call(self) -> None:
        with self._lock:
            if self._state == "closed":
                return
            wait = self._opened_at + self.reset_seconds - self._clock()
            if self._state == "open" and wait <= 0:
                self._state, self._probing = "half-open", False
                self._publish()
            if self._state == "half-open" and not self._probing:
                self._probing = True
                return
            raise CircuitOpenError(self.name, max(wait, 1.0))

    def success(self) -> None:
        with self._lock:
            self._state, self._failures, self._probing = "closed", 0, False
            self._publish()

    def failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._state == "half-open" or self._failures >= self.failure_threshold:
                self._state, self._opened_at, self._probing = "open", self._clock(), False
                self._publish()

    def release_probe(self) -> None:
        """The call ended without proving anything (e.g. it was cancelled); allow another probe."""
        with self._lock:
            self._probing = False

    @contextmanager
    def guard(self, counts_as_failure: Callable[[Exception], bool] = lambda _: True) -> Iterator[None]:
        self.before_call()
        try:
            yield
        except Exception as exc:
            if counts_as_failure(exc):
                self.failure()
            else:
                self.success()
            raise
        except BaseException:
            self.release_probe()
            raise
        self.success()


class RateLimiter:
    """Spaces calls evenly so that at most `per_second` start in any second."""

    def __init__(
        self,
        per_second: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._gap, self._clock, self._sleep, self._next = 1 / per_second, clock, sleep, 0.0

    def wait(self) -> None:
        now = self._clock()
        if now < self._next:
            self._sleep(self._next - now)
            now = self._next
        self._next = now + self._gap


def backoff(attempt: int, base: float = 0.2, cap: float = 5.0) -> float:
    """Exponential backoff with full jitter, so many clients do not retry in step."""
    return random.uniform(0, min(cap, base * 2**attempt))  # noqa: S311 - not security sensitive


class ResilientClient:
    """HTTP client for one upstream: timeout + retry (idempotent calls only) + circuit breaker."""

    def __init__(
        self,
        name: str,
        base_url: str,
        internal_token: str,
        *,
        timeout: float = 5.0,
        retries: int = 2,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self.name, self.retries = name, retries
        self.breaker = breaker or CircuitBreaker(name)
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout, connect=2.0),
            headers={"x-internal-token": internal_token},
            # Short keep-alive, so replicas added by autoscaling start to receive traffic quickly.
            limits=httpx.Limits(max_connections=50, keepalive_expiry=5.0),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def request(
        self, method: str, path: str, *, json: Any = None, params: Any = None, idempotent: bool | None = None
    ) -> Any:
        retryable = method in ("GET", "PUT", "DELETE") if idempotent is None else idempotent
        attempts = 1 + (self.retries if retryable else 0)
        headers = {}
        if rid := structlog.contextvars.get_contextvars().get("request_id"):
            headers["x-request-id"] = rid
        for attempt in range(attempts):
            last = attempt == attempts - 1
            try:
                with self.breaker.guard(
                    lambda e: not (isinstance(e, UpstreamError) and _client_error(e.status))
                ):
                    return await self._once(method, path, json, params, headers)
            except UpstreamError as exc:
                if last or (exc.status is not None and exc.status not in RETRYABLE_STATUS):
                    raise
                await asyncio.sleep(backoff(attempt))
        raise AssertionError("unreachable")

    async def _once(self, method: str, path: str, json: Any, params: Any, headers: dict[str, str]) -> Any:
        try:
            r = await self._http.request(method, path, json=json, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise UpstreamError(self.name, None, f"{self.name} did not respond") from exc
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", "request failed")
            except ValueError:
                detail = "request failed"
            raise UpstreamError(self.name, r.status_code, detail)
        return r.json()


def _client_error(status: int | None) -> bool:
    return status is not None and 400 <= status < 500 and status != 429
```


Three details matter:

- **Only repeatable calls are retried.** Repeating a `POST` could do the work twice, so callers must allow it explicitly.
- **A 4xx answer does not count as a failure.** It means that the request was wrong, not that the service is ill.
- **Waiting times are random.** Without that, all clients would come back in the same instant.

## 4. Database access

**`scout/common/db.py`**

```python
"""Postgres connection pool. Each service connects with its own role and sees its own schema."""

from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

type Pool = AsyncConnectionPool[AsyncConnection[dict[str, Any]]]


def make_pool(url: str, *, max_size: int = 8) -> Pool:
    return AsyncConnectionPool(
        url,
        min_size=1,
        max_size=max_size,
        timeout=5,
        open=False,
        kwargs={"row_factory": dict_row, "options": "-c statement_timeout=15000"},
        check=AsyncConnectionPool.check_connection,
    )


async def ping(pool: Pool) -> None:
    async with pool.connection(timeout=2) as conn:
        await conn.execute("select 1")
```


## 5. Migrations and roles

**`scout/common/migrate.py`**

```python
"""Applies db/migrations/*.sql once each, in name order, under an advisory lock.

Run it as the database owner before the services start:  python -m scout.common.migrate
"""

import os
import pathlib

import psycopg
from psycopg import sql

ROLES = ("marketdata", "screener", "agents", "gateway", "orders")


def main() -> None:
    folder = pathlib.Path(os.environ.get("MIGRATIONS_DIR", "db/migrations"))
    with psycopg.connect(os.environ["ADMIN_DATABASE_URL"], autocommit=True) as conn:
        conn.execute("select pg_advisory_lock(727001)")  # two deployers cannot migrate at once
        for role in ROLES:
            password = os.environ[f"{role.upper()}_DB_PASSWORD"]
            exists = conn.execute("select 1 from pg_roles where rolname = %s", (role,)).fetchone()
            verb = sql.SQL("alter" if exists else "create")
            conn.execute(
                sql.SQL("{} role {} login password {}").format(
                    verb, sql.Identifier(role), sql.Literal(password)
                )
            )
        conn.execute(
            "create table if not exists schema_migrations "
            "(name text primary key, applied_at timestamptz default now())"
        )
        done = {r[0] for r in conn.execute("select name from schema_migrations")}
        for file in sorted(folder.glob("*.sql")):
            if file.name in done:
                continue
            with conn.transaction():  # a failed file leaves nothing behind
                conn.execute(file.read_text().encode())
                conn.execute("insert into schema_migrations (name) values (%s)", (file.name,))
            print(f"applied {file.name}")
        print("database is up to date")


if __name__ == "__main__":
    main()
```


**`db/migrations/001_schemas.sql`**

```sql
-- One schema and one login role per service. No role can read another service's tables.
create schema marketdata authorization marketdata;
create schema screener   authorization screener;
create schema agents     authorization agents;
alter role marketdata set search_path = marketdata;
alter role screener   set search_path = screener;
alter role agents     set search_path = agents;
revoke all on schema public from public;

create table marketdata.instruments (
    symbol            text primary key,
    name              text not null default '',
    instrument_token  bigint not null,
    active            boolean not null default true
);

create table marketdata.candles (
    symbol  text   not null references marketdata.instruments(symbol),
    date    date   not null,
    open    double precision not null,
    high    double precision not null,
    low     double precision not null,
    close   double precision not null,
    volume  bigint not null,
    primary key (symbol, date),
    check (low <= high and close > 0 and volume >= 0)
);

-- One row per symbol for each stored snapshot date. JSONB, so that a new feature
-- needs a code change but no schema migration.
create table marketdata.features (
    symbol  text  not null references marketdata.instruments(symbol),
    date    date  not null,
    data    jsonb not null,
    primary key (symbol, date)
);
create index features_date on marketdata.features (date);

-- Your own holdings. The latest sync replaces the previous one.
create table marketdata.holdings (
    symbol         text primary key,
    quantity       double precision not null,
    average_price  double precision not null,
    last_price     double precision not null,
    synced_at      timestamptz not null default now()
);

create table screener.custom_strategies (
    id          text primary key,
    name        text not null,
    definition  jsonb not null,
    created_at  timestamptz not null default now()
);

create table screener.runs (
    id           uuid primary key,
    strategy_id  text not null,
    request      jsonb not null,
    as_of        date not null,
    matched      integer not null,
    symbols      text[] not null,
    created_at   timestamptz not null default now()
);

create table agents.jobs (
    id           uuid primary key,
    question     text not null,
    status       text not null check (status in ('queued','running','done','refused','failed')),
    result       jsonb,
    created_at   timestamptz not null default now(),
    finished_at  timestamptz
);

-- Every message one agent sends another. This is the audit trail.
create table agents.messages (
    job_id      uuid not null references agents.jobs(id) on delete cascade,
    seq         integer not null,
    sender      text not null,
    recipient   text not null,
    kind        text not null,
    payload     jsonb not null,
    created_at  timestamptz not null default now(),
    primary key (job_id, seq)
);

alter table marketdata.instruments owner to marketdata;
alter table marketdata.candles owner to marketdata;
alter table marketdata.features owner to marketdata;
alter table marketdata.holdings owner to marketdata;
alter table screener.custom_strategies owner to screener;
alter table screener.runs owner to screener;
alter table agents.jobs owner to agents;
alter table agents.messages owner to agents;
```


**`db/migrations/002_users_idempotency_observability.sql`**

```sql
-- People who may sign in. Owned by the gateway.
create schema gateway authorization gateway;
alter role gateway set search_path = gateway;
create table gateway.users (
    username       text primary key check (username ~ '^[a-z0-9_.-]{2,40}$'),
    password_hash  text not null,
    role           text not null check (role in ('viewer', 'analyst', 'admin')),
    disabled       boolean not null default false,
    created_at     timestamptz not null default now()
);
alter table gateway.users owner to gateway;

-- Who asked, and whether the answer may say which stocks are held.
alter table agents.jobs add column owner text not null default 'admin';
alter table agents.jobs add column may_see_holdings boolean not null default true;
-- The same key from the same person always means the same question.
alter table agents.jobs add column idempotency_key text;
create unique index jobs_idempotency on agents.jobs (owner, idempotency_key);
create index jobs_created on agents.jobs (created_at);

-- One row for each call to a language model.
create table agents.llm_calls (
    id              bigint generated always as identity primary key,
    job_id          uuid references agents.jobs(id) on delete cascade,
    agent           text not null,
    model           text not null,
    prompt_version  text not null,
    outcome         text not null,
    input_tokens    integer not null default 0,
    output_tokens   integer not null default 0,
    cost_usd        numeric(12, 6) not null default 0,
    latency_ms      integer not null default 0,
    created_at      timestamptz not null default now()
);
create index llm_calls_created on agents.llm_calls (created_at);
alter table agents.llm_calls owner to agents;

-- Which version of a strategy produced a result.
alter table screener.runs add column strategy_version text not null default '';
create index runs_created on screener.runs (created_at);
```


**`db/migrations/003_orders.sql`**

```sql
alter table marketdata.instruments add column tick_size double precision not null default 0.05;

-- Order plans. A plan is a proposal: nothing in Docker can turn it into an order. The order desk
-- on the host reads it, shows it to you, and places the orders after you confirmed them there.
create schema orders authorization orders;
alter role orders set search_path = orders;

create table orders.plans (
    id               uuid primary key,
    owner            text not null,
    idempotency_key  text not null,
    status           text not null default 'waiting' check (status in ('waiting', 'claimed', 'cancelled')),
    as_of            date not null,
    created_at       timestamptz not null default now(),
    expires_at       timestamptz not null,
    claimed_at       timestamptz,
    unique (owner, idempotency_key)
);

create table orders.lines (
    plan_id      uuid not null references orders.plans(id) on delete cascade,
    line         integer not null,
    symbol       text not null,
    name         text not null,
    quantity     integer not null check (quantity > 0),
    last_close   numeric(14, 4) not null,
    limit_price  numeric(14, 4) not null check (limit_price > 0),
    tick_size    numeric(10, 4) not null,
    state        text not null default 'waiting',
    order_id     text,
    message      text not null default '',
    updated_at   timestamptz not null default now(),
    primary key (plan_id, line),
    unique (plan_id, symbol)
);
alter table orders.plans owner to orders;
alter table orders.lines owner to orders;
```


**`db/migrations/004_live_accounts_news_sells.sql`**

```sql
-- Live prices: only the latest one for each stock.
create table marketdata.quotes (
    symbol          text primary key references marketdata.instruments(symbol) on delete cascade,
    price           double precision not null check (price > 0),
    previous_close  double precision not null check (previous_close > 0),
    open            double precision,
    at              timestamptz not null
);

-- Company accounts from files that the user imported.
create table marketdata.accounts (
    symbol       text primary key references marketdata.instruments(symbol) on delete cascade,
    data         jsonb not null,
    source       text not null,
    imported_at  timestamptz not null default now()
);

-- Headlines only, with a link to the full text.
create table marketdata.news (
    id         bigint generated always as identity primary key,
    symbol     text not null references marketdata.instruments(symbol) on delete cascade,
    title      text not null,
    url        text not null,
    source     text not null,
    published  timestamptz not null,
    unique (symbol, url, title)
);
create index news_by_stock on marketdata.news (symbol, published desc);
alter table marketdata.quotes owner to marketdata;
alter table marketdata.accounts owner to marketdata;
alter table marketdata.news owner to marketdata;

-- Plans can now also sell holdings, or protect them with a stop-loss.
alter table orders.plans add column kind text not null default 'buy' check (kind in ('buy', 'sell', 'stop'));
alter table orders.lines add column trigger_price numeric(14, 4) check (trigger_price > 0);
```


**`db/migrations/005_language_model.sql`**

```sql
-- What the language model says about a headline. Empty until it has read it.
alter table marketdata.news add column kind text;
alter table marketdata.news add column serious boolean;
create index news_unread on marketdata.news (published desc) where kind is null;

-- A job can also explain one suggestion, and it knows whether the owner of the installation asked.
alter table agents.jobs add column symbol text;
alter table agents.jobs add column is_owner boolean not null default false;
```


**`db/migrations/006_prices_within_the_day.sql`**

```sql
-- Prices in steps of five minutes, for the graphs of one day and five days. Kept for about two weeks.
create table marketdata.minutes (
    symbol  text not null references marketdata.instruments(symbol) on delete cascade,
    at      timestamptz not null,
    open    double precision not null,
    high    double precision not null,
    low     double precision not null,
    close   double precision not null check (close > 0),
    volume  bigint,                          -- unknown while the price comes from the live program
    live    boolean not null default false,  -- true: put together today, to be replaced after the close
    primary key (symbol, at)
);
alter table marketdata.minutes owner to marketdata;
```


**`db/migrations/007_sectors_sizes_trades.sql`**

```sql
-- What a company does and how large it is, to spread the money.
alter table marketdata.instruments add column sector text not null default '';
alter table marketdata.instruments add column size text check (size in ('Large', 'Mid', 'Small'));

-- Your own purchases and sales from Zerodha's tradebook. The tax depends on when you bought.
create table marketdata.trades (
    trade_id  text not null,
    symbol    text not null,
    day       date not null,
    side      text not null check (side in ('buy', 'sell')),
    quantity  double precision not null check (quantity > 0),
    price     double precision not null check (price >= 0),
    primary key (day, trade_id, symbol, side)
);
alter table marketdata.trades owner to marketdata;
```


To change the database later, add `005_something.sql`. Never edit a file that has been applied.

## 6. Contracts

These are the shapes that services exchange. The types reject anything unexpected at the border of each service.

**`scout/common/contracts.py`**

```python
"""The request and response shapes that services exchange. Changing one is an API change."""

from datetime import date as Date
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from scout.common.extra_fields import ACCOUNT_FIELDS

Symbol = Annotated[str, Field(pattern=r"^[A-Z0-9&\-]{1,30}$")]
FieldName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------- market data ----------
class Instrument(Strict):
    symbol: Symbol
    name: str = Field(default="", max_length=200)
    instrument_token: int
    tick_size: float = Field(default=0.05, gt=0, description="prices must be a multiple of this")


Size = Literal["Large", "Mid", "Small"]
Sector = Annotated[str, Field(min_length=2, max_length=80)]


class StockClass(Strict):
    """What a company does and how large it is. What is not given stays as it was."""

    symbol: Symbol
    sector: Sector | None = None
    size: Size | None = None


class Trade(Strict):
    """One purchase or sale of your own, from Zerodha's tradebook."""

    trade_id: str = Field(min_length=1, max_length=40)
    symbol: Symbol
    day: Date
    side: Literal["buy", "sell"]
    quantity: float = Field(gt=0)
    price: float = Field(ge=0)


class CandleBatch(Strict):
    """Candles are [date, open, high, low, close, volume], oldest first."""

    symbol: Symbol
    mode: Literal["append", "replace"]
    candles: list[tuple[Date, float, float, float, float, int]] = Field(min_length=1, max_length=12_000)


class MinuteBatch(Strict):
    """Prices in steps of five minutes, as [start, open, high, low, close, volume], oldest first. They
    replace everything that is stored for the days `first` to `last`."""

    symbol: Symbol
    first: Date
    last: Date
    complete: bool = Field(default=True, description="false while the last day is still trading")
    bars: list[tuple[AwareDatetime, float, float, float, float, int]] = Field(min_length=1, max_length=2000)


ChartRange = Literal["1d", "5d", "1m", "6m", "1y", "5y", "all"]


class Holding(Strict):
    symbol: Symbol
    quantity: float
    average_price: float
    last_price: float


class Quote(Strict):
    """The latest price of today."""

    symbol: Symbol
    price: float = Field(gt=0)
    previous_close: float = Field(gt=0)
    open: float | None = Field(default=None, gt=0)
    at: datetime
    trading: bool = Field(
        default=False, description="prices move, so this one belongs into the graph of today"
    )


class LoaderReport(Strict):
    """What the loader on the computer is doing, for the web page."""

    text: str = Field(default="", max_length=300)
    login: bool = False  # Kite wants a new sign-in
    busy: bool = False


class Accounts(Strict):
    """Figures of one company, named as in extra_fields.ACCOUNT_FIELDS."""

    symbol: Symbol
    source: str = Field(max_length=200)
    data: dict[str, float] = Field(min_length=1, max_length=40)

    @model_validator(mode="after")
    def known_fields(self) -> "Accounts":
        if unknown := self.data.keys() - ACCOUNT_FIELDS.keys():
            raise ValueError(f"unknown figures: {', '.join(sorted(unknown))}")
        return self


class NewsItem(Strict):
    symbol: Symbol
    title: str = Field(min_length=3, max_length=300)
    url: str = Field(pattern=r"^https?://[^\s\"'<>]{4,900}$")  # shown as a link, so no other schemes
    source: str = Field(max_length=100)
    published: datetime


# ---------- criteria ----------
class Condition(Strict):
    """Compares a field with a number, a range, or another field (optionally scaled)."""

    field: FieldName
    op: Literal["<", "<=", ">", ">=", "between"]
    value: float | None = None
    low: float | None = None
    high: float | None = None
    other: FieldName | None = None
    multiplier: float = 1.0

    @model_validator(mode="after")
    def one_right_hand_side(self) -> "Condition":
        if self.op == "between":
            if self.low is None or self.high is None or self.value is not None or self.other:
                raise ValueError("'between' needs low and high only")
            if self.low > self.high:
                raise ValueError("low must not be above high")
        elif (self.value is None) == (self.other is None) or self.low is not None or self.high is not None:
            raise ValueError("give either value or other")
        return self


class AllOf(Strict):
    all: list["Rule"] = Field(min_length=1, max_length=20)


class AnyOf(Strict):
    any: list["Rule"] = Field(min_length=1, max_length=20)


Rule = Condition | AllOf | AnyOf


class StrategyPart(Strict):
    """One strategy within a combination."""

    strategy_id: str = Field(max_length=80)
    params: dict[str, Any] = {}
    weight: float = Field(default=1.0, ge=0.1, le=10, description="how much this strategy counts in the fit")


class Selectable(StrategyPart):
    """What to look for: one strategy, or several together, plus extra criteria."""

    more: list[StrategyPart] = Field(default=[], max_length=7)
    need: int | None = Field(
        default=None, ge=1, le=8, description="how many strategies must match; 1 if not given"
    )
    extra_rules: list[Rule] = Field(default=[], max_length=20)
    min_turnover_cr: float = Field(default=5.0, ge=0, description="20-day average traded value, ₹ crore")
    sectors: list[Sector] = Field(default=[], max_length=60, description="only these; empty for all")
    sizes: list[Size | Literal["not known"]] = Field(
        default=[], max_length=4, description="only these; empty for all"
    )
    per_sector: int | None = Field(default=None, ge=1, le=50, description="most stocks from one sector")
    limit: int = Field(default=20, ge=1, le=200)


class ScreenRequest(Selectable):
    rank_by: FieldName | None = None
    descending: bool | None = None


class ScreenRow(Strict):
    rank: int
    symbol: str
    name: str
    sector: str = ""
    size: str = ""
    metrics: dict[str, float | None]
    matched_by: list[str] = Field(default=[], description="ids of the strategies that this stock matched")


class PartResult(Strict):
    strategy_id: str
    name: str
    version: str
    risk: str
    params: dict[str, Any]
    weight: float
    matched: int


class ScreenResult(Strict):
    run_id: str
    strategy_id: str
    strategy_name: str
    strategy_version: str = ""
    as_of: Date
    stale: bool = False
    params: dict[str, Any]
    parts: list[PartResult] = []
    need: int = 1
    notes: list[str] = []
    rank_by: str
    descending: bool
    universe_size: int
    matched: int
    rows: list[ScreenRow]


class CustomStrategy(Strict):
    """Saved from the web page: criteria, a combination of strategies, or both. The criteria-only
    form can also be written as a YAML file in plugins/strategies."""

    name: str = Field(min_length=3, max_length=80)
    idea: str = Field(default="", max_length=400)
    risk: str = Field(default="Your own criteria. Backtest them first.", max_length=400)
    keywords: list[str] = Field(default=[], max_length=20)
    rules: list[Rule] = Field(default=[], max_length=20)
    parts: list[StrategyPart] = Field(default=[], max_length=8)
    need: int = Field(default=1, ge=1, le=8)
    rank_by: FieldName = "turnover_cr_20d"
    descending: bool = True

    @model_validator(mode="after")
    def something_to_do(self) -> "CustomStrategy":
        if not self.rules and not self.parts:
            raise ValueError("give at least one criterion or one strategy")
        if self.parts and self.need > len(self.parts):
            raise ValueError("need is larger than the number of strategies")
        return self


class BacktestRequest(Selectable):
    cost_pct_per_trade_side: float = Field(default=0.15, ge=0, le=5)
    amount: float = Field(
        default=500_000, ge=1_000, le=1_000_000_000, description="₹ that are followed for the tax"
    )


class StockTestRequest(BacktestRequest):
    symbols: list[Symbol] = Field(min_length=1, max_length=20)


class ChosenStocks(Strict):
    symbols: list[Symbol] = Field(min_length=1, max_length=20)


# ---------- agents ----------
class ResearchRequest(Strict):
    question: str = Field(min_length=3, max_length=600)


IdempotencyKey = Annotated[str, Field(pattern=r"^[A-Za-z0-9_\-]{8,80}$")]


class ResearchJob(ResearchRequest):
    """What the gateway adds to a question before it passes it on."""

    owner: str = Field(max_length=40)
    may_see_holdings: bool
    is_owner: bool = False  # the person who installed the system; a Claude subscription answers only them
    symbol: Symbol | None = None  # set: explain the suggestion for this stock instead of screening
    idempotency_key: IdempotencyKey | None = None


class ExplainRequest(Strict):
    symbol: Symbol


class HeadlineLabel(Strict):
    """What the language model said about one stored headline."""

    id: int
    kind: str = Field(max_length=40)
    serious: bool


class ClaudeQuestion(Strict):
    """From the worker to the program outside Docker that asks Claude."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str = Field(pattern=r"^[0-9a-f\-]{36}$")
    expires: float  # seconds since 1970; afterwards nobody waits for the reply
    agent: str = Field(max_length=40)
    model: str = Field(max_length=60)
    effort: Literal["low", "medium", "high"]
    system: str = Field(max_length=60_000)
    user: str = Field(max_length=200_000)
    json_schema: dict[str, Any] = Field(alias="schema")


class ClaudeReply(Strict):
    output: dict[str, Any] | None = None
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    error: str = Field(default="", max_length=120)


# ---------- orders ----------
class Pick(Strict):
    symbol: Symbol
    fit: float | None = Field(default=None, ge=0, le=100)


class AllocationRequest(Strict):
    picks: list[Pick] = Field(min_length=1, max_length=20)
    amount: float = Field(gt=0, le=100_000_000, description="₹ to spend")
    method: Literal["equal", "calm", "fit"] = "equal"
    max_share_pct: float = Field(
        default=25, gt=0, le=100, description="largest share for one stock, % of the amount"
    )
    max_sector_pct: float = Field(
        default=100, gt=0, le=100, description="largest share for one sector, % of the amount"
    )
    price_buffer_pct: float = Field(
        default=0.5, ge=0, le=5, description="limit price above the last close, %"
    )


class PlanLine(Strict):
    symbol: Symbol
    quantity: int = Field(ge=1, le=1_000_000)
    stop_pct: float | None = Field(
        default=None, ge=1, le=50, description="stop-loss: this far below the price, %"
    )


class PlanRequest(Strict):
    """An order plan. The browser sends symbols and quantities only: prices come from our own data."""

    kind: Literal["buy", "sell", "stop"] = "buy"
    lines: list[PlanLine] = Field(min_length=1, max_length=20)
    # Buy: limit above the price. Sell: limit below it. Stop: limit below the trigger.
    price_buffer_pct: float = Field(default=0.5, ge=0, le=5)

    @model_validator(mode="after")
    def makes_sense(self) -> "PlanRequest":
        if len({x.symbol for x in self.lines}) != len(self.lines):
            raise ValueError("a stock is listed twice")
        if any((x.stop_pct is None) == (self.kind == "stop") for x in self.lines):
            raise ValueError("stop_pct belongs to every line of a stop-loss plan, and to no other")
        return self


class SaleLine(Strict):
    symbol: Symbol
    quantity: float = Field(gt=0, le=10_000_000)


class TaxRequest(Strict):
    """Sales that are only considered. Nothing is stored or ordered."""

    lines: list[SaleLine] = Field(min_length=1, max_length=200)


class PlanDraft(PlanRequest):
    owner: str = Field(max_length=40)
    idempotency_key: IdempotencyKey


LineState = Literal[
    "waiting",
    "sending",
    "submitted",
    "filled",
    "cancelled",
    "rejected",
    "unknown",
    "skipped",
    "active",
    "triggered",  # a stop-loss that waits at Zerodha, and one that has fired
]


class LineReport(Strict):
    """What the order desk tells us about one order."""

    state: LineState
    order_id: str | None = Field(default=None, max_length=40)
    message: str = Field(default="", max_length=500)


# ---------- suggestions ----------
class AdviceRequest(Strict):
    """Which stocks to judge: the given ones, everything you hold, or the best of all."""

    scope: Literal["symbols", "holdings", "best"] = "symbols"
    symbols: list[Symbol] = Field(default=[], max_length=50)
    limit: int = Field(default=10, ge=1, le=50)
    min_turnover_cr: float = Field(default=5, ge=0)


AllOf.model_rebuild()
AnyOf.model_rebuild()
```


Figures that exist only for today have a list of their own, because no backtest may use them:

**`scout/common/extra_fields.py`**

```python
"""Figures that exist only for today: live prices, and company accounts from files that you import.

They have no stored history. A backtest that used them would apply today's knowledge to the past, so
criteria with these fields work in screens and suggestions, and the backtest refuses them.
"""

LIVE_FIELDS = {
    "live_price": "Latest price today, ₹. Empty when the live program is not running",
    "live_change_pct": "Latest price against the previous close, %",
    "live_from_open_pct": "Latest price against today's opening price, %",
    "live_pct_from_sma200": "Latest price relative to the 200-day average, %",
    "live_pct_from_52w_high": "Latest price relative to the 52-week high, % (positive means a new high)",
}
ACCOUNT_FIELDS = {
    "acc_market_cap_cr": "Market value of the company, ₹ crore",
    "acc_pe": "Price divided by the profit per share of the last 12 months",
    "acc_roe_pct": "Return on equity, %",
    "acc_roce_pct": "Return on capital employed, %",
    "acc_debt_to_equity": "Borrowings divided by the owners' capital",
    "acc_interest_cover": "Profit before interest and tax divided by interest",
    "acc_sales_growth_3y_pct": "Growth of sales a year over 3 years, %",
    "acc_profit_growth_3y_pct": "Growth of profit a year over 3 years, %",
    "acc_sales_growth_yoy_pct": "Sales of the latest quarter against the same quarter a year ago, %",
    "acc_profit_growth_yoy_pct": "Profit of the latest quarter against the same quarter a year ago, %",
    "acc_dividend_yield_pct": "Dividend of a year against the price, %",
    "acc_promoter_pct": "Share of the company that the founders hold, %",
    "acc_pledged_pct": "Share of the founders' holding that is pledged for loans, %",
}
TODAY_FIELDS = LIVE_FIELDS | ACCOUNT_FIELDS


def how_to_fill(field: str) -> str:
    if field in LIVE_FIELDS:
        return "start scripts/live.sh during market hours"
    if field in ACCOUNT_FIELDS:
        return "import company accounts with scripts/import.sh accounts FILE"
    return "run scripts/sync.sh --rebuild"
```


## 7. Criteria and the plug-in host

`rules.py` evaluates criteria that are written as data. `plugins.py` watches the plug-ins folder. Both build on the kit `scout_sdk/`, which follows in guides 04 to 06, and are tested there.

**`scout/common/rules.py`**

```python
"""Evaluates user-written criteria. Rules are data, never code: nothing here calls eval()."""

import operator
from collections.abc import Iterable
from typing import Any

import pandas as pd

from scout.common.contracts import AllOf, AnyOf, Condition, CustomStrategy, Rule
from scout_sdk import Params, Strategy

OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}
MAX_CONDITIONS, MAX_DEPTH = 40, 5


class RuleError(ValueError):
    """The rule is well formed but cannot be used, e.g. it names an unknown field."""


def conditions(rules: Iterable[Rule], depth: int = 1) -> list[Condition]:
    if depth > MAX_DEPTH:
        raise RuleError(f"rules are nested deeper than {MAX_DEPTH} levels")
    found: list[Condition] = []
    for rule in rules:
        if isinstance(rule, Condition):
            found.append(rule)
        else:
            found += conditions(rule.all if isinstance(rule, AllOf) else rule.any, depth + 1)
    return found


def names_in(rules: list[Rule]) -> list[str]:
    """Every field that the rules mention, in order."""
    return [n for c in conditions(rules) for n in (c.field, c.other) if n]


def check(rules: list[Rule], known: Iterable[str]) -> None:
    flat, known = conditions(rules), set(known)
    if len(flat) > MAX_CONDITIONS:
        raise RuleError(f"more than {MAX_CONDITIONS} conditions")
    if unknown := {n for c in flat for n in (c.field, c.other) if n and n not in known}:
        raise RuleError(f"unknown field: {', '.join(sorted(unknown))}")


def evaluate(rule: Rule, f: pd.DataFrame) -> pd.Series:
    """True for each stock that satisfies the rule. Missing values never satisfy a condition."""
    if isinstance(rule, (AllOf, AnyOf)):
        parts = [evaluate(r, f) for r in (rule.all if isinstance(rule, AllOf) else rule.any)]
        result = parts[0]
        for part in parts[1:]:
            result = result & part if isinstance(rule, AllOf) else result | part
        return result
    left = f[rule.field]
    if rule.op == "between":
        return left.between(rule.low, rule.high)
    right: Any = f[rule.other] * rule.multiplier if rule.other else rule.value
    return OPS[rule.op](left, right).fillna(False).astype(bool)


def match_all(items: list[Rule], f: pd.DataFrame) -> pd.Series:
    mask = pd.Series(True, index=f.index)
    for rule in items:
        mask &= evaluate(rule, f)
    return mask


def as_strategy(id: str, c: CustomStrategy, version: str) -> Strategy:
    """Wraps criteria so that they behave like a strategy written in Python."""
    return Strategy(
        id=id,
        name=c.name,
        idea=c.idea,
        risk=c.risk,
        params=Params,
        rank_by=c.rank_by,
        descending=c.descending,
        evidence=tuple(dict.fromkeys(["close", *names_in(c.rules), c.rank_by])),
        screen=lambda f, _: match_all(c.rules, f),
        keywords=tuple(c.keywords),
        version=version,
    )
```


**`scout/common/plugins.py`**

```python
"""Loads the plug-ins folder and keeps up with changes to it, without a restart.

  plugins/fields/*.py          extra fields, calculated from candles   (market data and screener)
  plugins/strategies/*.py      strategies in Python                    (screener)
  plugins/strategies/*.yaml    strategies made of criteria only        (screener)

A new or changed file is checked first, in a process of its own. If it fails, the version that
worked before stays in use, and the reason appears in the status list.
"""

import hashlib
import json
import pathlib
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import structlog

from scout.common.contracts import CustomStrategy
from scout.common.rules import as_strategy, check
from scout_sdk import FIELDS, FieldScript, Strategy
from scout_sdk.check import ID, Plugin, load

log = structlog.get_logger()


@dataclass(frozen=True)
class Status:
    file: str
    state: str  # active, rejected, or "previous version active"
    provides: tuple[str, ...] = ()
    version: str = ""
    problems: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class Catalogue:
    """An unchanging picture of all plug-ins. Requests keep the one they started with."""

    strategies: dict[str, Strategy] = field(default_factory=dict)
    scripts: tuple[FieldScript, ...] = ()
    status: tuple[Status, ...] = ()

    @property
    def fields(self) -> dict[str, str]:
        return FIELDS | {s.name: s.meaning for s in self.scripts}


class PluginHost:
    def __init__(self, root: str | pathlib.Path, *, with_strategies: bool = True) -> None:
        self.root, self.with_strategies = pathlib.Path(root), with_strategies
        self.current = Catalogue()
        self._seen: dict[pathlib.Path, str] = {}
        self._good: dict[
            pathlib.Path, tuple[str, list[Plugin], tuple[str, ...]]
        ] = {}  # version, content, warnings

    def _scan(self) -> dict[pathlib.Path, str]:
        patterns = ["fields/*.py"] + (
            ["strategies/*.py", "strategies/*.yaml"] if self.with_strategies else []
        )
        paths = sorted(p for pattern in patterns for p in self.root.glob(pattern) if p.name[0] not in "._")
        return {p: hashlib.sha256(p.read_bytes()).hexdigest()[:12] for p in paths}

    def refresh(self) -> bool:
        """Looks at the folder and swaps in a new catalogue if something changed. Run it in a thread:
        the checks take seconds."""
        try:
            files = self._scan()
        except OSError as exc:  # e.g. an editor is just replacing a file; the next round sees it
            log.warning("plugin_scan_failed", error=str(exc))
            return False
        if files == self._seen and self.current.status:
            return False
        is_field = {p: p.parent.name == "fields" for p in files}
        fields_changed = {p: v for p, v in files.items() if is_field[p]} != {
            p: v for p, v in self._seen.items() if p.parent.name == "fields"
        }
        status: list[Status] = []
        scripts: dict[str, FieldScript] = {}
        self._take([p for p in files if is_field[p]], files, scripts, [], status, recheck=False)
        strategies: dict[str, Strategy] = {}
        good_fields = [p for p in files if is_field[p] and p in self._good]
        self._take(
            [p for p in files if not is_field[p]],
            files,
            strategies,
            good_fields,
            status,
            recheck=fields_changed,
        )
        self._good = {p: g for p, g in self._good.items() if p in files}
        self._seen = files
        self.current = Catalogue(dict(sorted(strategies.items())), tuple(scripts.values()), tuple(status))
        log.info("plugins_loaded", strategies=len(strategies), fields=len(scripts),
                 rejected=[s.file for s in status if s.state != "active"])  # fmt: skip
        return True

    def _take(
        self, paths: list[pathlib.Path], files: dict[pathlib.Path, str], into: dict[str, Any],
        fields: list[pathlib.Path], status: list[Status], *, recheck: bool,
    ) -> None:  # fmt: skip
        """Checks what is new, then registers every usable file under the names that it provides."""
        new = [p for p in paths if recheck or p not in self._good or self._good[p][0] != files[p]]
        verdicts = run_gate([p for p in new if p.suffix == ".py"], fields)
        for path in paths:
            problems: tuple[str, ...] = ()
            if path in new:
                verdict = verdicts.get(path, {"ok": True, "problems": [], "warnings": []})
                try:
                    if not verdict["ok"]:
                        raise ValueError(verdict["problems"][0])
                    content = self._read(path, files[path], fields)
                    self._good[path] = (files[path], content, tuple(verdict["warnings"]))
                except Exception as exc:
                    problems = (str(exc)[:500],)
                    if path in self._good and self._good[path][0] == files[path]:
                        del self._good[
                            path
                        ]  # unchanged, but a field it needs is gone: the old version is no help
            name = str(path.relative_to(self.root))
            if path not in self._good:
                status.append(Status(name, "rejected", problems=problems))
                continue
            version, content, warnings = self._good[path]
            ids = [x.id if isinstance(x, Strategy) else x.name for x in content]
            if taken := [i for i in ids if i in into]:
                status.append(
                    Status(
                        name, "rejected", problems=(f"already provided by another file: {', '.join(taken)}",)
                    )
                )
                continue
            into.update(zip(ids, content, strict=True))
            state = "previous version active" if problems else "active"
            status.append(Status(name, state, tuple(ids), version, problems, warnings))

    def _read(self, path: pathlib.Path, version: str, fields: list[pathlib.Path]) -> list[Plugin]:
        if path.suffix == ".py":
            content = load(path, version)
            wrong = FieldScript if path.parent.name == "strategies" else Strategy
            if any(isinstance(x, wrong) for x in content):
                raise ValueError("fields belong in plugins/fields, strategies in plugins/strategies")
            return content
        import yaml  # only the screener has this package

        if not ID.match(path.stem):
            raise ValueError("the file name becomes the id: use lower_case_with_underscores")
        custom = CustomStrategy(**yaml.safe_load(path.read_text()))
        if custom.parts:
            raise ValueError("combinations are saved from the web page, not written as a file")
        known = FIELDS.keys() | {
            x.name for p in fields for x in self._good[p][1] if isinstance(x, FieldScript)
        }
        check(custom.rules, known)
        if custom.rank_by not in known:
            raise ValueError(f"unknown field: {custom.rank_by}")
        return [as_strategy(path.stem, custom, version)]


def run_gate(
    paths: list[pathlib.Path], fields: list[pathlib.Path], per_file: float = 15
) -> dict[pathlib.Path, dict[str, Any]]:
    """Runs scout_sdk.check in a separate process without any of our secrets. If the process dies
    or hangs, the file it was working on is to blame; the others get another run."""
    verdicts: dict[pathlib.Path, dict[str, Any]] = {}
    while rest := [p for p in paths if p not in verdicts]:
        command = [
            sys.executable,
            "-m",
            "scout_sdk.check",
            "--json",
            *map(str, rest),
            "--fields",
            *map(str, fields),
        ]
        reason, seconds = "it stopped the check", 15 + per_file * len(rest)
        try:
            done = subprocess.run(  # noqa: S603 - our own program with file names as arguments
                command, capture_output=True, text=True, timeout=seconds, env={}, check=False
            )
            output = done.stdout
        except subprocess.TimeoutExpired as exc:
            output = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            reason = "it did not finish in time"
        for line in output.splitlines():
            try:
                verdict = json.loads(line)
                verdicts[pathlib.Path(verdict["file"])] = verdict
            except (json.JSONDecodeError, KeyError, TypeError):
                continue  # something that the plug-in printed
        if stuck := next((p for p in rest if p not in verdicts), None):
            verdicts[stuck] = {"file": str(stuck), "ok": False, "problems": [reason], "warnings": []}
    return verdicts


async def watch(host: PluginHost, every: float, after: Callable[[], None] = lambda: None) -> None:
    """Background task of a service: notice changes, never die."""
    import asyncio

    while True:
        await asyncio.sleep(every)
        try:
            if await asyncio.to_thread(host.refresh):
                after()
        except Exception:
            log.exception("plugin_refresh_failed")


__all__ = ["Catalogue", "PluginHost", "Status", "run_gate", "watch"]
```


## Checkpoint

**`tests/unit/test_resilience.py`**

```python
import asyncio

import httpx
import pytest
import respx

from scout.common import resilience
from scout.common.resilience import (
    CircuitBreaker,
    CircuitOpenError,
    RateLimiter,
    ResilientClient,
    UpstreamError,
)


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def fail(b):
    with pytest.raises(ValueError), b.guard():
        raise ValueError


def test_breaker_opens_probes_and_closes():
    clock = Clock()
    b = CircuitBreaker("t", failure_threshold=3, reset_seconds=30, clock=clock)
    for _ in range(3):
        fail(b)
    assert b.state == "open"
    with pytest.raises(CircuitOpenError):
        b.before_call()
    clock.now = 31
    b.before_call()  # the one probe
    with pytest.raises(CircuitOpenError):
        b.before_call()  # everyone else waits for its outcome
    b.success()
    assert b.state == "closed"


def test_failed_probe_opens_again_and_success_resets_the_count():
    clock = Clock()
    b = CircuitBreaker("t2", failure_threshold=2, reset_seconds=10, clock=clock)
    fail(b)
    with b.guard():
        pass
    fail(b)
    assert b.state == "closed"  # the two failures were not consecutive
    fail(b)
    clock.now = 11
    fail(b)
    assert b.state == "open"


async def test_cancelled_probe_does_not_block_the_breaker():
    clock = Clock()
    b = CircuitBreaker("t3", failure_threshold=1, reset_seconds=1, clock=clock)
    fail(b)
    clock.now = 2
    with pytest.raises(asyncio.CancelledError), b.guard():
        raise asyncio.CancelledError
    b.before_call()


def test_rate_limiter_spacing():
    clock, slept = Clock(), []

    def sleep(s):
        slept.append(s)
        clock.now += s

    limiter = RateLimiter(2, clock, sleep)
    for _ in range(4):
        limiter.wait()
    assert slept == [0.5, 0.5, 0.5]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(resilience, "backoff", lambda *_: 0)
    return ResilientClient(
        "up", "http://up", "token", retries=2, breaker=CircuitBreaker("up", failure_threshold=3)
    )


@respx.mock
async def test_get_is_retried_until_it_works(client):
    route = respx.get("http://up/x").mock(
        side_effect=[httpx.ConnectError("no"), httpx.Response(503), httpx.Response(200, json=1)]
    )
    assert await client.request("GET", "/x") == 1
    assert route.call_count == 3


@respx.mock
async def test_post_is_not_repeated(client):
    route = respx.post("http://up/x").mock(return_value=httpx.Response(503))
    with pytest.raises(UpstreamError):
        await client.request("POST", "/x")
    assert route.call_count == 1


@respx.mock
async def test_open_circuit_stops_calls_and_4xx_does_not_open_it(client):
    route = respx.get("http://up/x").mock(return_value=httpx.Response(404, json={"detail": "nope"}))
    for _ in range(10):
        with pytest.raises(UpstreamError):
            await client.request("GET", "/x")
    assert client.breaker.state == "closed" and route.call_count == 10
    route.mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises((UpstreamError, CircuitOpenError)):
        await client.request("GET", "/x")
    before = route.call_count
    with pytest.raises(CircuitOpenError):
        await client.request("GET", "/x")
    assert route.call_count == before
```


**`tests/unit/test_service.py`**

```python
"""What every service gets from the app factory."""

import httpx
import pytest
from fastapi import Depends

from scout.common.resilience import CircuitOpenError, UpstreamError
from scout.common.service import create_app, require_internal

TOKEN = "a-token-that-only-this-test-knows"


def client(ready=None):
    app = create_app("probe", ready=ready)

    @app.get("/v1/secret", dependencies=[Depends(require_internal(TOKEN))])
    async def secret():
        return "inside"

    @app.get("/v1/fails/{how}")
    async def fails(how: str):
        raise {
            "open": CircuitOpenError("neighbour", 7),
            "theirs": UpstreamError("neighbour", 500, "down"),
            "ours": UpstreamError("neighbour", 404, "no such thing"),
        }[how]

    return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://probe")


async def test_alive_is_not_the_same_as_ready():
    async def database_down():
        raise OSError

    async with client(database_down) as c:
        assert (await c.get("/healthz")).status_code == 200
        assert (await c.get("/readyz")).status_code == 503
    async with client() as c:
        assert (await c.get("/readyz")).json() == {"status": "ready"}


async def test_internal_routes_need_the_token():
    async with client() as c:
        assert (await c.get("/v1/secret")).status_code == 401
        assert (await c.get("/v1/secret", headers={"x-internal-token": "wrong"})).status_code == 401
        assert (await c.get("/v1/secret", headers={"x-internal-token": TOKEN})).json() == "inside"


@pytest.mark.parametrize(("how", "status"), [("open", 503), ("theirs", 502), ("ours", 404)])
async def test_a_failing_neighbour_gives_a_clear_answer(how, status):
    async with client() as c:
        r = await c.get(f"/v1/fails/{how}")
    assert r.status_code == status and r.json()["detail"]
    assert ("retry-after" in r.headers) == (how == "open")


async def test_request_id_and_metrics():
    async with client() as c:
        assert (await c.get("/healthz", headers={"x-request-id": "abc"})).headers["x-request-id"] == "abc"
        text = (await c.get("/metrics")).text
        assert 'http_requests_total{method="GET",route="/healthz",service="probe",status="200"}' in text
        assert (await c.get("/docs")).status_code == 404
```


**`tests/integration/test_migrations.py`**

```python
"""The database after the migrations: one schema per service, closed to all others."""

import psycopg
import pytest

from tests.integration.conftest import ADMIN, SERVICES

pytestmark = pytest.mark.integration


def test_every_file_was_applied_once():  # the fixture `migrated` ran the program twice
    with psycopg.connect(ADMIN) as c:
        names = [r[0] for r in c.execute("select name from schema_migrations order by name")]
    assert len(names) >= 3 and names == sorted(set(names))


@pytest.mark.parametrize("role", SERVICES)
def test_a_role_works_in_its_own_schema_and_in_no_other(url, role):
    tables = "select table_schema, table_name from information_schema.tables where table_schema = any(%s)"
    with psycopg.connect(ADMIN) as admin:
        found = admin.execute(tables, (list(SERVICES),)).fetchall()
    assert {s for s, _ in found} == set(SERVICES)
    with psycopg.connect(url(role), autocommit=True) as c:
        for schema, table in found:
            query = psycopg.sql.SQL("select count(*) from {}").format(psycopg.sql.Identifier(schema, table))
            if schema == role:
                c.execute(query)
            else:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(query)
```


```bash
.venv/bin/python -m pytest -q tests/unit/test_resilience.py tests/unit/test_service.py
```
