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
