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
