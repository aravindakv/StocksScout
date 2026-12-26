"""Live prices during market hours, for all stocks in the system.

  scripts/live.sh               every 30 seconds until the market closes
  scripts/live.sh --every 60
  scripts/live.sh --demo        one round of invented prices, no Kite needed

It only reads. Stop it with Ctrl+C at any time.
"""

import argparse
import os
import random
import time
from collections.abc import Callable
from datetime import datetime
from datetime import time as clock
from typing import Any

import httpx
import structlog

from scout.collector.kite_cli import KiteCli, KiteError, LoginRequired
from scout.collector.sync import IST, Scout, explain_errors, from_environment
from scout.common.resilience import CircuitOpenError
from scout.common.service import configure_logging

log = structlog.get_logger()


def market_open(now: datetime) -> bool:
    """Public holidays are not known here. On those days Kite keeps giving the last prices."""
    return now.weekday() < 5 and clock(9, 15) <= now.time() <= clock(15, 31)


def one_round(kite: KiteCli, scout: Scout, symbols: list[str], now: datetime) -> int:
    quotes = kite.quotes(symbols)
    if quotes:
        scout.call("PUT", "/quotes", [q | {"at": now.isoformat()} for q in quotes])
    return len(quotes)


def run(
    kite: KiteCli, scout: Scout, every: float,
    now: Callable[[], datetime] = lambda: datetime.now(IST), sleep: Callable[[float], None] = time.sleep,
) -> int:  # fmt: skip
    if not market_open(now()):
        log.info("market_closed", hint="live prices exist from 09:15 to 15:30, Monday to Friday")
        return 0
    symbols = [s["symbol"] for s in scout.call("GET", "/sync-state")]
    if not symbols:
        log.error("no_stocks", hint="run scripts/sync.sh first")
        return 1
    kite.check_session()
    rounds = 0
    while market_open(now()):
        try:
            count = one_round(kite, scout, symbols, now())
            rounds += 1
            if rounds == 1 or rounds % 20 == 0:
                log.info("live_prices", stocks=count, rounds=rounds)
        except LoginRequired:
            raise
        except (KiteError, CircuitOpenError, httpx.HTTPError) as exc:  # the next round may work again
            log.warning("round_failed", error=str(exc)[:200])
        sleep(every)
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
