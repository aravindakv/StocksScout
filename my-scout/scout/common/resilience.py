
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