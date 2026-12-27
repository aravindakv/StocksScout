"""Live prices during market hours, for all stocks in the system.

  scripts/live.sh               every 30 seconds until the market closes
  scripts/live.sh --every 60
  scripts/live.sh --demo        one round of invented prices, no Kite needed

It starts by asking for the hours of today that it missed, so that the graph of today has no hole. It
only reads. Stop it with Ctrl+C at any time.
"""

import argparse
import os
import random
import time
from collections.abc import Callable
from datetime import date, datetime
from datetime import time as clock
from typing import Any

import httpx
import structlog

from scout.collector.kite_cli import KiteCli, KiteError, LoginRequired
from scout.collector.sync import IST, Scout, explain_errors, from_environment, last_minute_day
from scout.common.resilience import CircuitOpenError
from scout.common.service import configure_logging

log = structlog.get_logger()


def market_open(now: datetime) -> bool:
    """Public holidays are not known here. On those days Kite keeps giving the last prices."""
    return now.weekday() < 5 and clock(9, 15) <= now.time() <= clock(15, 31)


class Rounds:
    """Asks for all prices, again and again. On a public holiday Kite repeats the last ones. Prices
    therefore count for the graph of today only after one of them has changed."""

    def __init__(self, kite: KiteCli, scout: Scout, symbols: list[str]) -> None:
        self.kite, self.scout, self.symbols = kite, scout, symbols
        self.first: dict[str, float] = {}
        self.trading = False

    def one(self, now: datetime) -> int:
        quotes = self.kite.quotes(self.symbols)
        self.trading = self.trading or any(
            self.first.get(q["symbol"], q["price"]) != q["price"] for q in quotes
        )
        self.first = self.first or {q["symbol"]: q["price"] for q in quotes}
        if quotes:
            now_ = {"at": now.isoformat(), "trading": self.trading}
            self.scout.call("PUT", "/quotes", [q | now_ for q in quotes])
        return len(quotes)


def fill_gap(kite: KiteCli, scout: Scout, missing: list[dict[str, Any]], today: date, seconds: float) -> None:
    """Brings the five-minute prices of today for as many stocks as fit into the pause between two rounds."""
    until = time.monotonic() + seconds
    while missing and time.monotonic() < until:
        s = missing.pop(0)
        try:
            if bars := kite.minute_candles(s["instrument_token"], today, today):
                scout.put_minutes(s["symbol"], today, today, bars, complete=False)
        except LoginRequired:
            raise
        except (KiteError, CircuitOpenError, httpx.HTTPError) as exc:
            log.warning("gap_not_filled", symbol=s["symbol"], error=str(exc)[:200])


def run(
    kite: KiteCli, scout: Scout, every: float,
    now: Callable[[], datetime] = lambda: datetime.now(IST), sleep: Callable[[float], None] = time.sleep,
) -> int:  # fmt: skip
    begun = now()
    if not market_open(begun):
        log.info("market_closed", hint="live prices exist from 09:15 to 15:30, Monday to Friday")
        return 0
    states = scout.call("GET", "/sync-state")
    if not states:
        log.error("no_stocks", hint="run scripts/sync.sh first")
        return 1
    kite.check_session()
    today = begun.date()
    missing = [s for s in states if last_minute_day(s) != today] if begun.time() >= clock(9, 20) else []
    prices = Rounds(kite, scout, [s["symbol"] for s in states])
    rounds = 0
    while market_open(now()):
        started = time.monotonic()
        try:
            count = prices.one(now())
            rounds += 1
            if rounds == 1 or rounds % 20 == 0:
                log.info("live_prices", stocks=count, rounds=rounds)
        except LoginRequired:
            raise
        except (KiteError, CircuitOpenError, httpx.HTTPError) as exc:  # the next round may work again
            log.warning("round_failed", error=str(exc)[:200])
        if prices.trading:
            fill_gap(kite, scout, missing, today, every * 0.8)
        sleep(max(0, every - (time.monotonic() - started)))
    log.info("market_closed", rounds=rounds)
    return 0


def demo(scout: Scout, at: datetime) -> int:
    from scout_sdk.sample import demo_universe

    known = {s["symbol"] for s in scout.call("GET", "/sync-state")}
    chance = random.Random(at.strftime("%H%M"))  # noqa: S311 - invented prices
    items: list[dict[str, Any]] = []
    for symbol, _, _, candles in demo_universe(at.date()):
        close = candles[-1][4]
        if symbol in known:
            price = round(close * (1 + chance.gauss(0, 0.015)), 2)
            items.append({"symbol": symbol, "price": price, "previous_close": close, "open": close})
    scout.call("PUT", "/quotes", [i | {"at": at.isoformat()} for i in items])
    log.info("demo_prices", stocks=len(items))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--every", type=float, default=30, help="seconds between two rounds, at least 10")
    parser.add_argument("--demo", action="store_true", help="invented prices, once")
    args = parser.parse_args()
    configure_logging("live")
    scout = from_environment()
    if args.demo:
        return demo(scout, datetime.now(IST))
    try:
        return run(KiteCli(os.environ.get("KITE_BIN", "kite")), scout, max(10, args.every))
    except (LoginRequired, CircuitOpenError) as exc:
        log.error("stopped", reason=str(exc))
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    explain_errors(main)
