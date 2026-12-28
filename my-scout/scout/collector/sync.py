"""Copies daily candles and holdings from Kite into Stock Scout.

  python -m scout.collector.sync                 daily sync (needs `kite auth login` first)
  python -m scout.collector.sync --demo          fills the system with invented stocks instead
  python -m scout.collector.sync --rebuild       recalculates the fields from the stored candles
  python -m scout.collector.sync --stocks list   only the stocks in data/universe.csv; otherwise STOCKS
                                                 in .env decides, and without it all companies on NSE

It runs on the host, next to the Kite session, and pushes data into the containers.
The session, which could place orders, therefore never enters a container.
"""

import argparse
import csv
import os
import pathlib
import sys
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any, NoReturn
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
import structlog

from scout.collector import classes
from scout.collector.kite_cli import Candle, KiteCli, KiteError, LoginRequired
from scout.common.resilience import CircuitOpenError
from scout.common.service import configure_logging
from scout_sdk.sample import demo_classes, demo_holdings, demo_minutes, demo_trades, demo_universe

log = structlog.get_logger()
IST = ZoneInfo("Asia/Kolkata")
WINDOW = timedelta(days=1999)  # Kite's limit for daily candles is 2,000 days per request
OLDEST = date(1990, 1, 1)
OVERLAP = timedelta(days=10)
FIVE_SESSIONS = timedelta(days=10)  # five trading days, also with a long weekend in between


def last_complete_day(now: datetime) -> date:
    """Today's candle is still moving until the market has closed, so use it only after 16:00 IST."""
    return now.date() if now.time() >= time(16, 0) else now.date() - timedelta(days=1)


def full_history(kite: KiteCli, token: int, end: date) -> list[Candle]:
    """Pages backwards until Kite has no older candles."""
    pages: list[list[Candle]] = []
    while end > OLDEST:
        start = max(OLDEST, end - WINDOW)
        page = kite.daily_candles(token, start, end)
        if not page:
            break
        pages.append(page)
        end = start - timedelta(days=1)
    return [c for page in reversed(pages) for c in page]


class Scout:
    """Client for the gateway's ingest routes."""

    def __init__(self, url: str, key: str) -> None:
        self.http = httpx.Client(base_url=url, headers={"authorization": f"Bearer {key}"}, timeout=60)

    def call(self, method: str, path: str, body: Any = None) -> Any:
        r = self.http.request(method, f"/api/ingest{path}", json=body)
        r.raise_for_status()
        return r.json()

    def put_candles(self, symbol: str, mode: str, candles: list[Candle]) -> str:
        return self.call("PUT", "/candles", {"symbol": symbol, "mode": mode, "candles": candles})["status"]

    def put_minutes(
        self, symbol: str, first: date, last: date, bars: list[Candle], *, complete: bool
    ) -> None:
        body = {"symbol": symbol, "first": f"{first}", "last": f"{last}", "complete": complete, "bars": bars}
        self.call("PUT", "/minutes", body)


def from_environment() -> Scout:
    return Scout(os.environ.get("SCOUT_URL", "http://localhost:8080"), os.environ["INGEST_KEY"])


def explain_errors(main: Callable[[], int]) -> NoReturn:
    """Runs a program of this folder and turns connection problems into one readable line."""
    try:
        sys.exit(main())
    except httpx.ConnectError:
        sys.exit("Stock Scout does not answer. Start it with: docker compose up -d --wait")
    except httpx.HTTPStatusError as exc:
        sys.exit(f"Stock Scout refused the data ({exc.response.status_code}): {exc.response.text[:300]}")


def read_universe(path: pathlib.Path) -> list[str]:
    """Reads the `Symbol` column. The NIFTY 500 file from niftyindices.com works unchanged."""
    with path.open(newline="", encoding="utf-8-sig") as f:
        symbols = [row["Symbol"].strip() for row in csv.DictReader(f)]
    return sorted({s for s in symbols if s and not s.startswith("DUMMY")})


def choose(universe: pathlib.Path, listed: dict[str, dict[str, Any]], stocks: str) -> list[str]:
    """The stocks to load. "all" means every company that Kite and AMFI's list have in common, and your own
    list. Kite alone names thousands of funds and bonds as well."""
    mine = read_universe(universe)
    if missing := [s for s in mine if s not in listed]:
        log.warning("not_on_nse", symbols=missing)
    wanted = set(mine)
    if stocks == "all":
        if not classes.SIZES.exists():
            from scout.collector import downloads  # only here, because it needs this module itself

            downloads.try_to_get_sizes()
        companies = classes.sizes(classes.SIZES).keys()
        if not companies:
            log.warning(
                "only_your_list", hint="AMFI's list of companies is missing: scripts/download.sh sizes"
            )
        wanted |= companies
    return classes.in_order(wanted & listed.keys(), mine)


def sync_symbol(kite: KiteCli, scout: Scout, state: dict[str, Any], end: date) -> str:
    symbol, token = state["symbol"], state["instrument_token"]
    if state["last_date"]:
        last = date.fromisoformat(state["last_date"])
        if last >= end:
            return "current"
        candles = kite.daily_candles(token, last - OVERLAP, end)
        if candles and scout.put_candles(symbol, "append", candles) == "ok":
            return "updated"
    candles = full_history(kite, token, end)
    if not candles:
        return "no data"
    scout.put_candles(symbol, "replace", candles)
    return "loaded in full"


def last_minute_day(state: dict[str, Any]) -> date | None:
    """The last day for which the final five-minute prices are stored."""
    at = state.get("last_minute")
    return datetime.fromisoformat(at).astimezone(IST).date() if at else None


def sync_minutes(kite: KiteCli, scout: Scout, states: list[dict[str, Any]], end: date) -> int:
    """The five-minute prices for the graphs of one day and five days. One request for each stock."""
    behind = [s for s in states if (last_minute_day(s) or date.min) < end]
    failed = 0
    for n, s in enumerate(behind, 1):
        first = end - FIVE_SESSIONS
        try:
            if bars := kite.minute_candles(s["instrument_token"], first, end):
                scout.put_minutes(s["symbol"], first, end, bars, complete=True)
        except (LoginRequired, CircuitOpenError):
            raise
        except (KiteError, httpx.HTTPError) as exc:
            log.error("minutes_failed", symbol=s["symbol"], error=str(exc))
            failed += 1
        if n % 25 == 0 or n == len(behind):
            log.info("progress_minutes", done=n, of=len(behind), failed=failed)
    return failed


def sync(kite: KiteCli, scout: Scout, universe: pathlib.Path, end: date, stocks: str = "list") -> int:
    kite.check_session()
    listed = kite.nse_equities()
    wanted = choose(universe, listed, stocks)
    log.info("stocks_chosen", stocks=len(wanted), choice=stocks)
    items = [
        {
            "symbol": s,
            "name": listed[s].get("name") or "",
            "instrument_token": int(listed[s]["instrument_token"]),
            "tick_size": listed[s].get("tick_size") or 0.05,
        }
        for s in wanted
    ]
    scout.call("PUT", "/instruments", items)
    scout.call("PUT", "/classes", classes.known(universe, {str(i["symbol"]) for i in items}))
    scout.call("PUT", "/holdings", kite.holdings())

    outcomes: dict[str, int] = {}
    place = {s: n for n, s in enumerate(wanted)}
    states = sorted(scout.call("GET", "/sync-state"), key=lambda s: place.get(s["symbol"], len(place)))
    for n, state in enumerate(states, 1):
        try:
            outcome = sync_symbol(kite, scout, state, end)
        except (LoginRequired, CircuitOpenError):
            raise  # nothing further can succeed; a rerun continues where this one stopped
        except (KiteError, httpx.HTTPError) as exc:
            log.error("symbol_failed", symbol=state["symbol"], error=str(exc))
            outcome = "failed"
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        if n % 25 == 0 or n == len(states):
            log.info(
                "progress", done=n, of=len(states), **{k.replace(" ", "_"): v for k, v in outcomes.items()}
            )
    # Last, because screens and suggestions do not need it.
    failed = sync_minutes(kite, scout, states, end)
    return 1 if max(outcomes.get("failed", 0), failed) > len(states) * 0.05 else 0


def load_demo(scout: Scout) -> int:
    universe = demo_universe(end=last_complete_day(datetime.now(IST)))
    scout.call(
        "PUT", "/instruments", [{"symbol": s, "name": n, "instrument_token": t} for s, n, t, _ in universe]
    )
    scout.call("PUT", "/classes", demo_classes(universe))
    for symbol, _, _, candles in universe:
        scout.put_candles(symbol, "replace", candles)
        bars = demo_minutes(candles)
        scout.put_minutes(
            symbol,
            date.fromisoformat(candles[-5][0]),
            date.fromisoformat(candles[-1][0]),
            bars,
            complete=True,
        )
    scout.call("PUT", "/holdings", demo_holdings(universe))
    scout.call("PUT", "/trades", demo_trades(universe))
    log.info("demo_loaded", stocks=len(universe))
    return 0


def rebuild(scout: Scout) -> int:
    states = scout.call("GET", "/sync-state")
    for state in states:
        scout.call("PUT", f"/features/{quote(state['symbol'], safe='')}")
    log.info("fields_recalculated", stocks=len(states))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--demo", action="store_true", help="load invented stocks, no Kite needed")
    parser.add_argument("--rebuild", action="store_true", help="recalculate the fields of all stocks")
    parser.add_argument("--universe", type=pathlib.Path, default=pathlib.Path("data/universe.csv"))
    parser.add_argument("--stocks", choices=["all", "list"], default=os.environ.get("STOCKS") or "all")
    args = parser.parse_args()
    configure_logging("collector")
    scout = from_environment()
    if args.demo:
        return load_demo(scout)
    if args.rebuild:
        return rebuild(scout)
    try:
        kite = KiteCli(os.environ.get("KITE_BIN", "kite"))
        return sync(kite, scout, args.universe, last_complete_day(datetime.now(IST)), args.stocks)
    except (LoginRequired, CircuitOpenError) as exc:
        log.error("stopped", reason=str(exc))
        return 2


if __name__ == "__main__":
    explain_errors(main)
