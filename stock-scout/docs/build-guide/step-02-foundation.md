# Step 2: The foundation

**Goal:** a service that answers health checks, counts its requests, and protects itself from slow neighbours. All later services start from it.

**More about it:** `docs/03-foundation.md`

## Create

Settings come from environment variables only. A short or missing secret stops a service at the start.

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


The shapes of all data that services exchange. Anything unexpected is refused at the border of a service. The file already contains the shapes of later steps; read only the parts you need now.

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


It uses this list of figures that exist only for today:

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


Circuit breaker, retry and rate limiter:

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


The app factory. Every service gets the same logs, metrics and health checks from it.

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


And the tests:

**`tests/conftest.py`**

```python
import os

# Services read their settings on import, so the values must exist before any test module loads.
os.environ.setdefault("INTERNAL_TOKEN", "test-internal-token-0123456789")
os.environ.setdefault("LLM_PROVIDER", "stub")
```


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


## Test this step

```bash test
.venv/bin/python -m pytest -q tests/unit/test_resilience.py tests/unit/test_service.py
```

Expected: `13 passed`.

## Try it by hand

Start an empty service in one terminal:

```bash
.venv/bin/python -c "
import uvicorn
from scout.common.service import create_app
uvicorn.run(create_app('hello'), port=8000, access_log=False)"
```

Ask it from another:

```bash
curl -s localhost:8000/healthz
curl -s localhost:8000/metrics | grep http_requests_total
```

You see `{"status":"ok"}` and a counter that grows with every call. Stop it with Ctrl+C.

**Experiment:** in `resilience.py`, find where the breaker opens. Change the number of failures and run the tests. Which test notices?

## If it fails

| You see | Do this |
|---|---|
| `internal_token … Field required` | `tests/conftest.py` is missing |
| `async def functions are not natively supported` | `pyproject.toml` lacks the part `[tool.pytest.ini_options]` |

## Done

```bash
git add . && git commit -m "Step 2: foundation"
```
