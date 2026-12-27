# Step 12: The collector and your Kite account

**Goal:** read prices and holdings through Kite CLI. This part can only read.

**More about it:** `docs/05-kite-account.md`, `docs/17-suggestions.md`

## Create

The wrapper knows five commands, all of them reading. Everything else raises an error.

**`scout/collector/kite_cli.py`**

```python
"""Runs the `kite` binary for the collector, and can only read. (Orders: see scout/desk.)

`kite` acts on a live trading account, so this wrapper:
  * accepts five fixed read commands, and builds every argument itself;
  * never uses a shell and never passes --confirm;
  * never reads or logs config.json or the access token.
"""

import json
import pathlib
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from datetime import date, datetime
from typing import Any, ClassVar

import structlog

from scout.common.resilience import CircuitBreaker, RateLimiter, backoff

log = structlog.get_logger()
READ_COMMANDS = {
    ("doctor",),
    ("portfolio", "holdings"),
    ("market", "instruments"),
    ("market", "ohlc"),
    ("historical", "candles"),
}
Candle = tuple[str, float, float, float, float, int]  # the first part is a date, or a date with time


class KiteError(Exception):
    """Kite rejected the call or could not be reached."""


class LoginRequired(KiteError):
    """There is no valid session. Only a person can fix this, with `kite auth login`."""


class KiteCli:
    allowed: ClassVar[set[tuple[str, ...]]] = READ_COMMANDS

    def __init__(self, binary: str = "kite", *, retries: int = 3, timeout: float = 30) -> None:
        self.binary, self.retries, self.timeout = binary, retries, timeout
        self.breaker = CircuitBreaker("kite-cli", failure_threshold=5, reset_seconds=60)
        # Kite allows 3 historical requests a second; stay below it.
        self.historical_limit = RateLimiter(2.5)

    def _run(
        self,
        command: tuple[str, ...],
        *options: str,
        timeout: float | None = None,
        retries: int | None = None,
    ) -> Any:
        if command not in self.allowed or any(o.startswith("--confirm") for o in options):
            raise PermissionError(f"command not allowed: {' '.join(command)}")
        retries = self.retries if retries is None else retries
        for attempt in range(retries + 1):
            try:
                with self.breaker.guard(lambda e: not isinstance(e, LoginRequired)):
                    return self._once([self.binary, "--json", *command, *options], timeout or self.timeout)
            except LoginRequired:
                raise
            except KiteError as exc:
                if attempt == retries:
                    raise
                pause = backoff(attempt, base=1.0, cap=20)
                log.warning("kite_retry", command=" ".join(command), error=str(exc), sleep=round(pause, 1))
                time.sleep(pause)
        raise AssertionError("unreachable")

    def _once(self, argv: list[str], timeout: float) -> Any:
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603
        except FileNotFoundError:
            raise SystemExit("`kite` is not installed or not on PATH. See guide 02.") from None
        except subprocess.TimeoutExpired:
            raise KiteError("kite did not answer in time") from None
        try:
            payload = json.loads(done.stdout)
        except json.JSONDecodeError:
            raise KiteError(f"unexpected output (exit {done.returncode}): {done.stderr[:200]}") from None
        if done.returncode == 0:
            return payload
        error = payload.get("error", {}) if isinstance(payload, dict) else {}
        kind, message = error.get("type", "Error"), error.get("message", "kite failed")
        if kind == "MissingSession" or "auth login" in message or "TokenException" in message:
            raise LoginRequired(message)
        raise KiteError(f"{kind}: {message}")

    def check_session(self) -> None:
        """`kite doctor` makes one read-only call, so it proves that the session works."""
        try:
            self._run(("doctor",), retries=0)
        except KiteError as exc:
            raise LoginRequired("Kite is not ready. Run `kite auth login`, then `kite doctor`.") from exc

    def nse_equities(self) -> dict[str, dict[str, Any]]:
        """Symbol -> instrument, for NSE cash equities, from Kite's daily instrument list."""
        with tempfile.TemporaryDirectory() as folder:
            out = pathlib.Path(folder) / "instruments.json"
            # The list is about 90 MB, so the first call of the day takes a while.
            self._run(("market", "instruments"), "--out", str(out), timeout=600)
            records = json.loads(out.read_text())
        return {
            r["tradingsymbol"]: r
            for r in records
            if r.get("exchange") == "NSE" and r.get("segment") == "NSE" and r.get("instrument_type") == "EQ"
        }

    def daily_candles(self, token: int, start: date, end: date) -> list[Candle]:
        self.historical_limit.wait()
        payload = self._run(
            ("historical", "candles"),
            "--instrument-token", str(int(token)),
            "--interval", "day",
            "--from", f"{start:%Y-%m-%d} 00:00:00",
            "--to", f"{end:%Y-%m-%d} 23:59:59",
        )  # fmt: skip
        return clean_candles(payload["candles"])

    def minute_candles(self, token: int, start: date, end: date) -> list[Candle]:
        """Steps of five minutes. Kite gives at most 100 days of them in one request."""
        self.historical_limit.wait()
        payload = self._run(
            ("historical", "candles"),
            "--instrument-token", str(int(token)),
            "--interval", "5minute",
            "--from", f"{start:%Y-%m-%d} 00:00:00",
            "--to", f"{end:%Y-%m-%d} 23:59:59",
        )  # fmt: skip
        # Kite writes +0530, the standard form is +05:30.
        return clean_candles(payload["candles"], lambda t: datetime.fromisoformat(t).isoformat())

    def quotes(self, symbols: list[str]) -> list[dict[str, Any]]:
        """The latest prices of up to 1,000 stocks in one request. Kite allows one a second."""
        found: list[dict[str, Any]] = []
        for i in range(0, len(symbols), 1000):
            if i:
                time.sleep(1.1)
            got = self._run(("market", "ohlc"), *(f"NSE:{s}" for s in symbols[i : i + 1000]))
            for key, q in got.items():
                if q["last_price"] > 0 and q["ohlc"]["close"] > 0:  # zero means: not traded yet
                    found.append({
                        "symbol": key.removeprefix("NSE:"), "price": q["last_price"],
                        "previous_close": q["ohlc"]["close"], "open": q["ohlc"]["open"] or None,
                    })  # fmt: skip
        return found

    def holdings(self) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        for h in self._run(("portfolio", "holdings")):
            quantity = (
                h.get("quantity", 0) + h.get("t1_quantity", 0) + h.get("collateral_quantity", 0)
                + (h.get("mtf") or {}).get("quantity", 0)
            )  # fmt: skip
            if quantity <= 0 or not re.fullmatch(r"[A-Z0-9&\-]{1,30}", h["tradingsymbol"]):
                continue
            merged[h["tradingsymbol"]] = {
                "symbol": h["tradingsymbol"], "quantity": quantity,
                "average_price": h["average_price"], "last_price": h["last_price"],
            }  # fmt: skip
        return list(merged.values())


def clean_candles(raw: list[list[Any]], stamp_of: Callable[[str], str] = lambda t: t[:10]) -> list[Candle]:
    """Keeps plausible candles in date order. A broken row is dropped and logged, not repaired."""
    good: dict[str, Candle] = {}
    for row in raw:
        stamp, o, h, low, c, v = row[:6]
        if None in (o, h, low, c) or not (0 < low <= h and o > 0 and c > 0):
            log.warning("bad_candle", row=row[:6])
            continue
        good[stamp_of(stamp)] = (stamp_of(stamp), o, h, low, c, int(v or 0))
    return [good[d] for d in sorted(good)]
```


**`scout/collector/sync.py`**

```python
"""Copies daily candles and holdings from Kite into Stock Scout.

  python -m scout.collector.sync                 daily sync (needs `kite auth login` first)
  python -m scout.collector.sync --demo          fills the system with invented stocks instead
  python -m scout.collector.sync --rebuild       recalculates the fields from the stored candles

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

from scout.collector.kite_cli import Candle, KiteCli, KiteError, LoginRequired
from scout.common.resilience import CircuitOpenError
from scout.common.service import configure_logging
from scout_sdk.sample import demo_holdings, demo_minutes, demo_universe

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


def sync(kite: KiteCli, scout: Scout, universe: pathlib.Path, end: date) -> int:
    kite.check_session()
    wanted, listed = read_universe(universe), kite.nse_equities()
    if missing := [s for s in wanted if s not in listed]:
        log.warning("not_on_nse", symbols=missing)
    items = [
        {
            "symbol": s,
            "name": listed[s].get("name") or "",
            "instrument_token": int(listed[s]["instrument_token"]),
            "tick_size": listed[s].get("tick_size") or 0.05,
        }
        for s in wanted
        if s in listed
    ]
    scout.call("PUT", "/instruments", items)
    scout.call("PUT", "/holdings", kite.holdings())

    outcomes: dict[str, int] = {}
    states = scout.call("GET", "/sync-state")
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
    args = parser.parse_args()
    configure_logging("collector")
    scout = from_environment()
    if args.demo:
        return load_demo(scout)
    if args.rebuild:
        return rebuild(scout)
    try:
        kite = KiteCli(os.environ.get("KITE_BIN", "kite"))
        return sync(kite, scout, args.universe, last_complete_day(datetime.now(IST)))
    except (LoginRequired, CircuitOpenError) as exc:
        log.error("stopped", reason=str(exc))
        return 2


if __name__ == "__main__":
    explain_errors(main)
```


**`scripts/sync.sh`**

```bash
#!/usr/bin/env bash
# Daily sync. Any options are passed on, for example: scripts/sync.sh --demo
set -euo pipefail
cd "$(dirname "$0")/.."
# Take the two values this script needs instead of loading every secret into the environment.
INGEST_KEY="$(sed -n 's/^INGEST_KEY=//p' .env)"
PORT="$(sed -n 's/^PORT=//p' .env)"
export INGEST_KEY SCOUT_URL="http://localhost:${PORT:-8080}"
exec .venv/bin/python -m scout.collector.sync "$@"
```


**`data/universe.csv`**

```text
Company Name,Symbol
Asian Paints,ASIANPAINT
Axis Bank,AXISBANK
Bajaj Finance,BAJFINANCE
Bharti Airtel,BHARTIARTL
Cipla,CIPLA
Dr. Reddy's Laboratories,DRREDDY
HCL Technologies,HCLTECH
HDFC Bank,HDFCBANK
Hindustan Unilever,HINDUNILVR
ICICI Bank,ICICIBANK
Infosys,INFY
ITC,ITC
Kotak Mahindra Bank,KOTAKBANK
Larsen & Toubro,LT
Mahindra & Mahindra,M&M
Maruti Suzuki,MARUTI
Nestle India,NESTLEIND
NTPC,NTPC
Power Grid,POWERGRID
Reliance Industries,RELIANCE
State Bank of India,SBIN
Sun Pharma,SUNPHARMA
Tata Consultancy Services,TCS
Tata Steel,TATASTEEL
Titan,TITAN
UltraTech Cement,ULTRACEMCO
Wipro,WIPRO
```


Live prices during the day:

**`scout/collector/live.py`**

```python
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
```


**`scripts/live.sh`**

```bash
#!/usr/bin/env bash
# Live prices during market hours. Sign in to Kite first: kite auth login
set -euo pipefail
cd "$(dirname "$0")/.."
INGEST_KEY="$(sed -n 's/^INGEST_KEY=//p' .env)"
PORT="$(sed -n 's/^PORT=//p' .env)"
export INGEST_KEY SCOUT_URL="http://localhost:${PORT:-8080}"
exec .venv/bin/python -m scout.collector.live "$@"
```


Company accounts from Screener.in, and headlines from feeds. Both read files that you saved yourself:

**`scout/collector/accounts.py`**

```python
"""Reads company accounts from files that you downloaded from Screener.in.

Two kinds of file work:
  * the CSV of a screen ("Export" below the results). One file covers many companies. Add columns such as
    "Return on capital employed" with "Edit columns" before you export;
  * the Excel file of one company ("Export to Excel" on its page), with --symbol, because that file
    does not contain the NSE symbol.

Columns that are not known here are listed and skipped, never guessed.
"""

import csv
import pathlib
import re
from typing import Any

import openpyxl

# The name on Screener.in, in small letters -> our name.
COLUMNS = {
    "market capitalization": "acc_market_cap_cr",
    "price to earning": "acc_pe",
    "return on equity": "acc_roe_pct",
    "return on capital employed": "acc_roce_pct",
    "debt to equity": "acc_debt_to_equity",
    "interest coverage ratio": "acc_interest_cover",
    "sales growth 3years": "acc_sales_growth_3y_pct",
    "profit growth 3years": "acc_profit_growth_3y_pct",
    "yoy quarterly sales growth": "acc_sales_growth_yoy_pct",
    "yoy quarterly profit growth": "acc_profit_growth_yoy_pct",
    "dividend yield": "acc_dividend_yield_pct",
    "promoter holding": "acc_promoter_pct",
    "pledged percentage": "acc_pledged_pct",
}
IDENTITY = {"name", "bse code", "nse code", "industry", "industry group", "isin code", "current price"}


class FileProblem(Exception):
    """The file cannot be used. The message says why."""


def number(text: Any) -> float | None:
    if isinstance(text, (int, float)):
        return float(text)
    try:
        return float(str(text).replace(",", "").replace("%", "").strip())
    except ValueError:
        return None


def simple(header: str) -> str:
    return re.sub(r"\s+", " ", header.replace("_", " ")).strip().lower()


def from_screen(path: pathlib.Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Returns one entry per company, and the columns that were skipped."""
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        headers = {h: simple(h) for h in reader.fieldnames or [] if h}
        code = next((h for h, s in headers.items() if s == "nse code"), None)
        if code is None:
            raise FileProblem("there is no column “NSE Code”. Is this the CSV of a Screener.in screen?")
        used = {h: COLUMNS[s] for h, s in headers.items() if s in COLUMNS}
        if not used:
            raise FileProblem(
                "none of its columns is known here. Add some with “Edit columns” on Screener.in"
            )
        items = []
        for row in reader:
            data = {name: v for h, name in used.items() if (v := number(row.get(h))) is not None}
            symbol = (row.get(code) or "").strip().upper()
            if symbol and data:
                items.append({"symbol": symbol, "source": path.name[:200], "data": data})
    return items, sorted(h for h, s in headers.items() if s not in COLUMNS and s not in IDENTITY)


def growth(values: list[float | None], years: int) -> float | None:
    """Growth a year, in %. Undefined if the first or the last value is a loss."""
    if len(values) <= years or not values[-1] or not values[-1 - years]:
        return None
    first, last = values[-1 - years], values[-1]
    return (
        None
        if first is None or last is None or first <= 0 or last <= 0
        else ((last / first) ** (1 / years) - 1) * 100
    )


def from_company(path: pathlib.Path, symbol: str) -> dict[str, Any]:
    """Calculates the figures from the sheet "Data Sheet" of a company file."""
    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    if "Data Sheet" not in book.sheetnames:
        raise FileProblem(
            "there is no sheet “Data Sheet”. Is this the Excel file of a company from Screener.in?"
        )
    sections: dict[str, dict[str, list[float | None]]] = {}
    current = sections.setdefault("META", {})
    for row in book["Data Sheet"].iter_rows(values_only=True):
        name = str(row[0]).strip() if row and row[0] else ""
        if name.rstrip(":").upper() in (
            "PROFIT & LOSS",
            "QUARTERS",
            "BALANCE SHEET",
            "CASH FLOW",
            "PRICE",
            "DERIVED",
        ):
            current = sections.setdefault(name.rstrip(":").upper(), {})
        elif name and name != "Report Date":
            values = [number(v) if v is not None else None for v in row[1:]]
            while values and values[-1] is None:
                values.pop()
            current.setdefault(name.lower(), values)
    book.close()

    def last(section: str, name: str) -> float | None:
        values = sections.get(section, {}).get(name) or [None]
        return values[-1]

    def series(section: str, name: str) -> list[float | None]:
        return sections.get(section, {}).get(name, [])

    profit, sales = series("PROFIT & LOSS", "net profit"), series("PROFIT & LOSS", "sales")
    if not sales and not profit:
        raise FileProblem("no yearly sales or profit found in “Data Sheet”")
    capital, reserves = last("BALANCE SHEET", "equity share capital"), last("BALANCE SHEET", "reserves")
    debt = last("BALANCE SHEET", "borrowings") or 0.0
    before_tax, interest = (
        last("PROFIT & LOSS", "profit before tax"),
        last("PROFIT & LOSS", "interest") or 0.0,
    )
    value = (sections["META"].get("market capitalization") or [None])[0]
    figures: dict[str, float | None] = {
        "acc_market_cap_cr": value,
        "acc_sales_growth_3y_pct": growth(sales, 3),
        "acc_profit_growth_3y_pct": growth(profit, 3),
    }
    if value and profit and profit[-1] and profit[-1] > 0:
        figures["acc_pe"] = value / profit[-1]
    if capital is not None and reserves is not None and (own := capital + reserves) > 0:
        figures["acc_debt_to_equity"] = debt / own
        if profit and profit[-1] is not None:
            figures["acc_roe_pct"] = profit[-1] / own * 100
        if before_tax is not None:
            figures["acc_roce_pct"] = (before_tax + interest) / (own + debt) * 100
    if before_tax is not None and interest > 0:
        figures["acc_interest_cover"] = (before_tax + interest) / interest
    data = {k: round(v, 2) for k, v in figures.items() if v is not None}
    return {"symbol": symbol.upper(), "source": path.name[:200], "data": data}
```


**`scout/collector/news.py`**

```python
"""Reads headlines from RSS and Atom files and finds the company they belong to.

Files that you saved in your browser always work. Addresses in data/feeds.txt are fetched as well.
Add only feeds whose terms allow automatic reading: the National Stock Exchange, for example,
publishes feeds for readers, but its terms of use forbid automated collection.
"""

import pathlib
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from defusedxml import ElementTree

IST = ZoneInfo("Asia/Kolkata")
MAX_BYTES = 5_000_000
ENDINGS = re.compile(r"\b(limited|ltd|private|pvt|the|company|co|corporation|corp|india|industries|inc)\b")


class FeedProblem(Exception):
    """The feed cannot be read. The message says why."""


def simple(name: str, *, loose: bool = False) -> str:
    """“Infosys Ltd.” and “INFOSYS LIMITED” become the same."""
    text = re.sub(r"[^a-z0-9 ]", " ", name.lower().replace("&", " and "))
    text = ENDINGS.sub(" ", text) if loose else re.sub(r"\b(limited|ltd)\b", " ", text)
    return " ".join(text.split())


def names(stocks: list[dict[str, Any]], more: dict[str, str]) -> dict[str, str]:
    """Simplified company name -> symbol. A name that fits two stocks is left out, not guessed."""
    found: dict[str, str | None] = {}
    for s in stocks:
        for name in {s.get("name") or "", more.get(s["symbol"], "")} - {""}:
            for key in {simple(name), simple(name, loose=True)}:
                if len(key) >= 3:
                    found[key] = s["symbol"] if found.get(key, s["symbol"]) == s["symbol"] else None
    return {k: v for k, v in found.items() if v}


def when(text: str) -> datetime | None:
    text = text.strip()
    try:
        return datetime.strptime(text, "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST)  # as NSE writes it
    except ValueError:
        pass
    for read in (parsedate_to_datetime, datetime.fromisoformat):
        try:
            t = read(text)
        except (ValueError, TypeError):
            continue
        return t if t.tzinfo else t.replace(tzinfo=UTC)
    return None


def items(xml: bytes, source: str) -> list[dict[str, Any]]:
    if len(xml) > MAX_BYTES:
        raise FeedProblem("the file is larger than 5 MB")
    try:
        root = ElementTree.fromstring(xml)
    except Exception as exc:  # noqa: BLE001 - broken XML and forbidden constructs alike
        raise FeedProblem(f"not a readable feed ({type(exc).__name__})") from None
    out = []
    for node in root.iter():
        if node.tag.rpartition("}")[2] not in ("item", "entry"):
            continue
        part = {c.tag.rpartition("}")[2]: c for c in node}

        def text(*tags: str, part: dict[str, Any] = part) -> str:
            found = next((part[t] for t in tags if t in part), None)
            raw = "" if found is None else (found.text or found.get("href") or "")
            return " ".join(re.sub(r"<[^>]+>", " ", raw).split())

        published = when(text("pubDate", "published", "updated", "date"))
        if published and (link := text("link", "guid", "id")).startswith(("http://", "https://")):
            out.append({"title": text("title"), "text": text("description", "summary"), "url": link,
                        "source": source, "published": published})  # fmt: skip
    return out


def assign(entries: list[dict[str, Any]], known: dict[str, str]) -> list[dict[str, Any]]:
    """Exchange feeds have the company as title. In newspapers the name stands somewhere in the title,
    so there only names of two or more words count: single words such as “Titan” mean too many things."""
    out = []
    for e in entries:
        exact = known.get(simple(e["title"])) or known.get(simple(e["title"], loose=True))
        if exact:
            symbols, title = {exact}, e["text"].split("|SUBJECT")[0].strip() or e["title"]
        else:
            words = f" {simple(e['title'])} "
            symbols = {s for name, s in known.items() if " " in name and f" {name} " in words}
            title = e["title"]
        for symbol in sorted(symbols):
            if len(title) >= 3 and re.fullmatch(r"https?://[^\s\"'<>]{4,900}", e["url"]):
                out.append({"symbol": symbol, "title": title[:300], "url": e["url"], "source": e["source"][:100],
                            "published": e["published"].isoformat()})  # fmt: skip
    return out


def feeds(path: pathlib.Path) -> list[str]:
    if not path.exists():
        return []
    lines = [x.strip() for x in path.read_text(encoding="utf-8").splitlines()]
    return [x for x in lines if x.startswith("https://")]


def fetch(url: str) -> bytes:
    try:
        r = httpx.get(
            url, timeout=20, follow_redirects=True, headers={"user-agent": "stock-scout (personal use)"}
        )
        r.raise_for_status()
    except httpx.HTTPError as exc:
        raise FeedProblem(f"not reachable ({type(exc).__name__})") from None
    return r.content
```


**`scout/collector/imports.py`**

```python
"""Imports company accounts and news.

scripts/import.sh accounts screen.csv                      a screen exported from Screener.in
scripts/import.sh accounts Infosys.xlsx --symbol INFY      the Excel file of one company
scripts/import.sh news announcements.xml                   a feed that you saved in your browser
scripts/import.sh news                                     the feeds listed in data/feeds.txt
"""

import argparse
import csv
import pathlib
import sys
from urllib.parse import urlsplit

import structlog

from scout.collector import accounts, news
from scout.collector.sync import Scout, explain_errors, from_environment
from scout.common.service import configure_logging

log = structlog.get_logger()


def import_accounts(scout: Scout, files: list[pathlib.Path], symbol: str | None) -> int:
    known = {s["symbol"] for s in scout.call("GET", "/sync-state")}
    failed = 0
    skipped: list[str]
    for path in files:
        try:
            if path.suffix.lower() == ".xlsx":
                if not symbol:
                    raise accounts.FileProblem("say which company it is, for example: --symbol INFY")
                items, skipped = [accounts.from_company(path, symbol)], []
            else:
                items, skipped = accounts.from_screen(path)
        except (accounts.FileProblem, OSError, UnicodeDecodeError) as exc:
            log.error("not_imported", file=path.name, reason=str(exc))
            failed = 1
            continue
        mine = [i for i in items if i["symbol"] in known]
        if mine:
            scout.call("PUT", "/accounts", mine)
        log.info("accounts_imported", file=path.name, companies=len(mine), not_in_your_list=len(items) - len(mine),
                 figures=sorted({k for i in mine for k in i["data"]}), skipped_columns=skipped)  # fmt: skip
    return failed


def import_news(scout: Scout, files: list[pathlib.Path], feeds: pathlib.Path, universe: pathlib.Path) -> int:
    with universe.open(newline="", encoding="utf-8-sig") as f:
        official = {r["Symbol"].strip(): r.get("Company Name", "") for r in csv.DictReader(f)}
    known = news.names(scout.call("GET", "/sync-state"), official)
    sources: list[pathlib.Path | str] = list(files) if files else list(news.feeds(feeds))
    if not sources:
        log.error("no_source", hint=f"name a file, or add addresses to {feeds}")
        return 1
    failed = 0
    for s in sources:
        name = s.name if isinstance(s, pathlib.Path) else (urlsplit(s).hostname or "feed")
        try:
            entries = news.items(s.read_bytes() if isinstance(s, pathlib.Path) else news.fetch(s), name)
        except (news.FeedProblem, OSError) as exc:
            log.error("not_imported", source=name, reason=str(exc))
            failed = 1
            continue
        found = news.assign(entries, known)
        new = scout.call("PUT", "/news", found[:3000])["new"] if found else 0
        log.info("news_imported", source=name, headlines=len(entries), about_your_stocks=len(found), new=new)
    return failed


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("what", choices=["accounts", "news"])
    parser.add_argument("files", nargs="*", type=pathlib.Path)
    parser.add_argument("--symbol", help="NSE symbol, for the Excel file of one company")
    args = parser.parse_args()
    configure_logging("import")
    if args.what == "accounts" and not args.files:
        sys.exit("Name at least one file from Screener.in.")
    scout = from_environment()
    if args.what == "accounts":
        return import_accounts(scout, args.files, args.symbol)
    return import_news(scout, args.files, pathlib.Path("data/feeds.txt"), pathlib.Path("data/universe.csv"))


if __name__ == "__main__":
    explain_errors(main)
```


**`scripts/import.sh`**

```bash
#!/usr/bin/env bash
# Imports company accounts or news. Run it without options to see examples.
set -euo pipefail
# Paths of files are meant from where you are, so make them absolute before changing the folder.
args=()
for a in "$@"; do [[ -f "$a" ]] && args+=("$(realpath "$a")") || args+=("$a"); done
set -- "${args[@]:---help}"
cd "$(dirname "$0")/.."
INGEST_KEY="$(sed -n 's/^INGEST_KEY=//p' .env)"
PORT="$(sed -n 's/^PORT=//p' .env)"
export INGEST_KEY SCOUT_URL="http://localhost:${PORT:-8080}"
exec .venv/bin/python -m scout.collector.imports "$@"
```


**`data/feeds.txt`**

```text
# Addresses of RSS or Atom feeds, one per line, that scripts/import.sh news reads.
# Add only feeds whose terms allow automatic reading. Lines that do not begin with https:// are ignored.
```


```bash
chmod +x scripts/sync.sh scripts/live.sh scripts/import.sh
```

The tests use your real `kite` program, but send it to an imitation of Kite's API on your own computer:

**`tests/unit/test_collector.py`**

```python
"""The collector with a scripted `kite`. tests/contract runs the same calls against the real program."""

import json
import stat
import sys
from datetime import date, datetime

import pytest

from scout.collector import kite_cli, sync
from scout.collector.kite_cli import KiteCli, KiteError, LoginRequired, clean_candles
from scout.collector.sync import (
    IST,
    full_history,
    last_complete_day,
    read_universe,
    sync_minutes,
    sync_symbol,
)


@pytest.fixture
def kite(tmp_path, monkeypatch):
    """Creates a `kite` program that prints the given payloads in turn and records its arguments."""
    monkeypatch.setattr(kite_cli.time, "sleep", lambda _: None)

    def make(*replies):
        script, log, queue = tmp_path / "kite", tmp_path / "args", tmp_path / "replies"
        queue.write_text(json.dumps(replies))
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            f"log, queue = pathlib.Path({str(log)!r}), pathlib.Path({str(queue)!r})\n"
            "log.open('a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "code, *rest = json.loads(queue.read_text())\n"
            "queue.write_text(json.dumps(rest or [code]))\n"
            "print(json.dumps(code[1])); sys.exit(code[0])\n"
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        cli = KiteCli(str(script))
        cli.calls = lambda: [json.loads(x) for x in log.read_text().splitlines()]
        return cli

    return make


def error(kind, message):
    return (1, {"ok": False, "error": {"type": kind, "message": message}})


C = ["2026-12-17T00:00:00+0530", 100, 110, 95, 105, 1000]


def test_only_five_read_commands_can_run(kite):
    cli = kite((0, {}))
    for command in [
        ("orders", "place"),
        ("gtt", "place"),
        ("request", "post"),
        ("auth", "logout"),
        ("config", "show"),
    ]:
        with pytest.raises(PermissionError):
            cli._run(command)
    with pytest.raises(PermissionError):
        cli._run(("portfolio", "holdings"), "--confirm")


def test_candle_request_and_result(kite):
    cli = kite((0, {"candles": [C]}))
    assert cli.daily_candles(408065, date(2026, 12, 1), date(2026, 12, 17)) == [
        ("2026-12-17", 100, 110, 95, 105, 1000)
    ]
    assert cli.calls()[0] == [
        "--json", "historical", "candles", "--instrument-token", "408065", "--interval", "day",
        "--from", "2026-12-01 00:00:00", "--to", "2026-12-17 23:59:59",
    ]  # fmt: skip


def test_temporary_error_is_retried(kite):
    cli = kite(error("NetworkException", "too many requests"), (0, {"candles": [C]}))
    assert len(cli.daily_candles(1, date(2026, 12, 1), date(2026, 12, 17))) == 1


@pytest.mark.parametrize(
    "reply",
    [
        error("MissingSession", "not logged in; run `kite auth login`"),
        error("Error", "session expired; run `kite auth login`"),
    ],
)
def test_missing_session_is_not_retried(kite, reply):
    cli = kite(reply)
    with pytest.raises(LoginRequired):
        cli.daily_candles(1, date(2026, 12, 1), date(2026, 12, 17))
    assert len(cli.calls()) == 1


def test_permanent_error_gives_up(kite):
    with pytest.raises(KiteError, match="InputException"):
        kite(error("InputException", "invalid token")).daily_candles(1, date(2026, 12, 1), date(2026, 12, 17))


def test_holdings_add_up_all_kinds_of_quantity(kite):
    rows = [
        {"tradingsymbol": "AARON", "quantity": 1, "t1_quantity": 2, "collateral_quantity": 3, "mtf": {"quantity": 1000},
         "average_price": 161, "last_price": 352.95},
        {"tradingsymbol": "SOLD", "quantity": 0, "average_price": 1, "last_price": 1},
    ]  # fmt: skip
    assert kite((0, rows)).holdings() == [
        {"symbol": "AARON", "quantity": 1006, "average_price": 161, "last_price": 352.95}
    ]


def test_broken_candles_are_dropped():
    bad = ["2026-12-16T00:00:00+0530", 100, 90, 95, 105, 1]
    zero = ["2026-12-15T00:00:00+0530", 0, 0, 0, 0, 0]
    assert [c[0] for c in clean_candles([C, bad, zero])] == ["2026-12-17"]


def test_unfinished_day_is_not_used():
    assert last_complete_day(datetime(2026, 12, 24, 15, 59, tzinfo=IST)) == date(2026, 12, 23)
    assert last_complete_day(datetime(2026, 12, 24, 16, 0, tzinfo=IST)) == date(2026, 12, 24)


class FakeKite:
    def __init__(self, first=date(2010, 1, 4)):
        self.first, self.windows = first, []

    def daily_candles(self, token, start, end):
        self.windows.append((start, end))
        return (
            []
            if end < self.first
            else [(max(start, self.first).isoformat(), 1, 1, 1, 1, 1), (end.isoformat(), 1, 1, 1, 1, 1)]
        )


def test_full_history_pages_backwards_without_gaps_within_the_limit():
    k = FakeKite()
    rows = full_history(k, 1, date(2026, 12, 24))
    assert rows[0][0] == "2010-01-04" and [r[0] for r in rows] == sorted(r[0] for r in rows)
    assert all((e - s).days < 2000 for s, e in k.windows)
    assert all(
        (newer[0] - older[1]).days == 1 for newer, older in zip(k.windows, k.windows[1:], strict=False)
    )


class FakeScout:
    def __init__(self, append="ok"):
        self.append, self.puts = append, []

    def put_candles(self, symbol, mode, rows):
        self.puts.append(mode)
        return self.append if mode == "append" else "ok"


@pytest.mark.parametrize(
    ("last_date", "append", "outcome", "puts"),
    [
        ("2026-12-24", "ok", "current", []),
        ("2026-12-23", "ok", "updated", ["append"]),
        ("2026-12-23", "needs_backfill", "loaded in full", ["append", "replace"]),
        (None, "ok", "loaded in full", ["replace"]),
    ],
)
def test_sync_decision(last_date, append, outcome, puts):
    scout = FakeScout(append)
    state = {"symbol": "X", "instrument_token": 1, "last_date": last_date}
    assert sync_symbol(FakeKite(), scout, state, date(2026, 12, 24)) == outcome
    assert scout.puts == puts


def test_universe_file_format(tmp_path):
    p = tmp_path / "u.csv"
    p.write_text(
        "\ufeffCompany Name,Industry,Symbol,Series,ISIN Code\nInfosys,IT,INFY,EQ,X\nM and M,Auto,M&M,EQ,Y\nz,z,DUMMYABC,EQ,Z\n"
    )
    assert read_universe(p) == ["INFY", "M&M"]
    assert len(read_universe(sync.pathlib.Path("data/universe.csv"))) >= 25


# ---------- prices within the day ----------
class Minutes:
    """Kite and Stock Scout in one, for the five-minute prices."""

    def __init__(self, bars=(("2026-12-24T09:15:00+05:30", 1, 1, 1, 1, 1),), fail=()):
        self.bars, self.fail, self.asked, self.stored = list(bars), fail, [], []

    def minute_candles(self, token, start, end):
        self.asked.append((token, start, end))
        if token in self.fail:
            raise KiteError("busy")
        return self.bars

    def put_minutes(self, symbol, first, last, bars, *, complete):
        self.stored.append((symbol, complete))


def test_minutes_are_fetched_only_for_stocks_that_need_them():
    m, day = Minutes(fail=(3,)), date(2026, 12, 24)
    states = [
        {"symbol": "NEW", "instrument_token": 1, "last_minute": None},
        {"symbol": "DONE", "instrument_token": 2, "last_minute": "2026-12-24T09:55:00+00:00"},
        {"symbol": "BUSY", "instrument_token": 3, "last_minute": "2026-12-23T09:55:00+00:00"},
        {"symbol": "OLD", "instrument_token": 4, "last_minute": "2026-12-23T09:55:00+00:00"},
    ]
    assert sync_minutes(m, m, states, day) == 1  # one failed, and the next one still came
    assert [a[0] for a in m.asked] == [1, 3, 4] and m.asked[0][1:] == (date(2026, 12, 14), day)
    assert m.stored == [("NEW", True), ("OLD", True)]


def test_minutes_keep_their_time(kite):
    row = ["2026-12-24T09:15:00+0530", 100, 110, 95, 105, 1000]
    cli = kite((0, {"candles": [row, ["2026-12-24T09:20:00+0530", *row[1:]]]}))
    got = cli.minute_candles(1, date(2026, 12, 14), date(2026, 12, 24))
    assert [g[0] for g in got] == ["2026-12-24T09:15:00+05:30", "2026-12-24T09:20:00+05:30"]
    assert "5minute" in cli.calls()[0]
```


**`tests/unit/test_live.py`**

```python
from datetime import datetime, timedelta

import pytest

from scout.collector.kite_cli import KiteError, LoginRequired
from scout.collector.live import market_open, run
from scout.collector.sync import IST

OPEN = datetime(2026, 12, 24, 15, 30, tzinfo=IST)


class Kite:
    def __init__(self, *answers):
        self.answers, self.gaps = list(answers), []

    def minute_candles(self, token, start, end):
        self.gaps.append(token)
        return [("2026-12-24T09:15:00+05:30", 1, 1, 1, 1, 1)]

    def check_session(self):
        pass

    def quotes(self, symbols):
        answer = self.answers.pop(0) if self.answers else []
        if isinstance(answer, Exception):
            raise answer
        return answer


class Scout:
    def __init__(self):
        self.sent, self.minutes = [], []

    def call(self, method, path, body=None):
        if path == "/sync-state":
            return [{"symbol": "A", "instrument_token": 7, "last_minute": None}]
        self.sent.append(body)

    def put_minutes(self, symbol, first, last, bars, *, complete):
        self.minutes.append((symbol, first, last, complete))


def clock(start=OPEN, step=30):
    times = (start + timedelta(seconds=step * i) for i in range(1000))
    return lambda: next(times)


QUOTE = {"symbol": "A", "price": 1.0, "previous_close": 1.0, "open": 1.0}


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        ("2026-12-24 09:14", False),
        ("2026-12-24 09:15", True),
        ("2026-12-24 15:31", True),
        ("2026-12-24 15:32", False),
        ("2026-12-26 11:00", False),
    ],
)
def test_market_hours(when, expected):
    assert market_open(datetime.fromisoformat(when).replace(tzinfo=IST)) is expected


def test_it_sends_prices_and_ends_with_the_market():
    scout = Scout()
    assert run(Kite([QUOTE], [QUOTE]), scout, 30, clock(), lambda _: None) == 0
    assert scout.sent and scout.sent[0][0]["at"].startswith("2026-12-24T15:3")


def test_one_failed_round_does_not_end_it():
    scout = Scout()
    run(Kite(KiteError("busy"), [QUOTE]), scout, 30, clock(OPEN.replace(minute=28)), lambda _: None)
    assert len(scout.sent) == 1


def test_a_lost_session_ends_it():
    with pytest.raises(LoginRequired):
        run(Kite(LoginRequired("sign in")), Scout(), 30, clock(), lambda _: None)


def test_nothing_is_asked_when_the_market_is_closed():
    assert run(Kite(AssertionError()), Scout(), 30, clock(OPEN.replace(hour=20)), lambda _: None) == 0


def test_prices_count_for_the_graph_only_when_the_market_moves():
    scout, higher = Scout(), QUOTE | {"price": 1.1}
    run(Kite([QUOTE], [QUOTE], [higher], [higher]), scout, 30, clock(OPEN.replace(minute=26)), lambda _: None)
    assert [s[0]["trading"] for s in scout.sent] == [False, False, True, True]
    holiday = Scout()  # Kite repeats the last price all day
    kite = Kite(*[[QUOTE]] * 5)
    run(kite, holiday, 30, clock(OPEN.replace(minute=26)), lambda _: None)
    assert not any(s[0]["trading"] for s in holiday.sent) and holiday.minutes == [] == kite.gaps


def test_the_hours_before_the_start_are_filled_once():
    scout, higher = Scout(), QUOTE | {"price": 1.1}
    kite = Kite([QUOTE], [higher], [QUOTE], [higher])
    run(kite, scout, 30, clock(OPEN.replace(hour=11)), lambda _: None)
    day = OPEN.date()
    assert kite.gaps == [7] and scout.minutes == [("A", day, day, False)]
```


**`tests/unit/test_accounts.py`**

```python
import openpyxl
import pytest

from scout.collector.accounts import FileProblem, from_company, from_screen, growth
from scout.common.contracts import Accounts

HEAD = "Name,BSE Code,NSE Code,Industry,Current Price,Price to Earning,Return on capital employed,Debt to equity,Graham Number"


def test_a_screen_with_many_companies(tmp_path):
    path = tmp_path / "screen.csv"
    path.write_text(
        f'\ufeff{HEAD}\nInfosys,500209,INFY,IT,1080,"1,024.5",37.5,0.1,900\nOnly BSE,1,,X,1,2,3,4,5\nNo figures,2,EMPTY,X,1,,,,\n',
        encoding="utf-8",
    )
    items, skipped = from_screen(path)
    assert items == [
        {
            "symbol": "INFY",
            "source": "screen.csv",
            "data": {"acc_pe": 1024.5, "acc_roce_pct": 37.5, "acc_debt_to_equity": 0.1},
        }
    ]
    assert skipped == ["Graham Number"]
    Accounts(**items[0])


@pytest.mark.parametrize(
    ("text", "reason"), [("a,b\n1,2\n", "NSE Code"), ("NSE Code,Graham Number\nA,1\n", "Edit columns")]
)
def test_another_file_is_explained(tmp_path, text, reason):
    (tmp_path / "x.csv").write_text(text)
    with pytest.raises(FileProblem, match=reason):
        from_screen(tmp_path / "x.csv")


def company(tmp_path, sheet="Data Sheet", **change):
    rows = {
        "COMPANY NAME": ["TEST LTD"], "META": [], "Market Capitalization": [2000], "PROFIT & LOSS": [],
        "Report Date": ["Mar-23", "Mar-24", "Mar-25", "Mar-26"], "Sales": [100, 110, 121, 133.1], "Interest": [5, 5, 5, 10],
        "Profit before tax": [20, 25, 30, 140], "Net profit": [50, 60, 80, 100], "Quarters": [], "sales": [1, 1, 1, 1],
        "BALANCE SHEET": [], "Equity Share Capital": [50, 50, 50, 50], "Reserves": [350, 380, 400, 450], "Borrowings": [100, 100, 100, 250],
    }  # fmt: skip
    book = openpyxl.Workbook()
    book.active.title = sheet
    for name, values in (rows | change).items():
        book.active.append([name, *values])
    book.save(tmp_path / "Test.xlsx")
    return tmp_path / "Test.xlsx"


def test_the_file_of_one_company(tmp_path):
    a = from_company(company(tmp_path), "test")
    assert a["symbol"] == "TEST" and a["data"] == {
        "acc_market_cap_cr": 2000, "acc_pe": 20, "acc_sales_growth_3y_pct": 10, "acc_profit_growth_3y_pct": 25.99,
        "acc_debt_to_equity": 0.5, "acc_roe_pct": 20, "acc_roce_pct": 20, "acc_interest_cover": 15,
    }  # fmt: skip
    Accounts(**a)


def test_a_loss_gives_no_price_to_profit_and_no_growth(tmp_path):
    data = from_company(company(tmp_path, **{"Net profit": [50, 60, 80, -10]}), "T")["data"]
    assert "acc_pe" not in data and "acc_profit_growth_3y_pct" not in data and data["acc_roe_pct"] == -2


def test_a_workbook_of_something_else(tmp_path):
    with pytest.raises(FileProblem, match="Data Sheet"):
        from_company(company(tmp_path, sheet="Budget"), "T")


def test_growth_needs_enough_years():
    assert growth([1, 2], 3) is None and growth([100, 0, 0, 800], 3) == pytest.approx(100)
```


**`tests/unit/test_news.py`**

```python
import pytest

from scout.collector.news import FeedProblem, assign, feeds, items, names, simple, when

STOCKS = [{"symbol": "INFY", "name": "INFOSYS"}, {"symbol": "TITAN", "name": "TITAN COMPANY"}, {"symbol": "SBIN", "name": "STATE BANK OF INDIA"},
          {"symbol": "X1", "name": "ACME INDIA"}, {"symbol": "X2", "name": "ACME"}]  # fmt: skip
KNOWN = names(STOCKS, {"INFY": "Infosys Ltd."})
NSE = """<?xml version="1.0"?><rss><channel><item><title>Infosys Limited</title><link>https://nse.example/1.xml</link>
<description>Infosys Limited has informed the Exchange about Resignation of Auditor |SUBJECT: Change</description>
<pubDate>24-Dec-2026 15:51:15</pubDate></item></channel></rss>"""
PAPER = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>State Bank of India raises rates; Titan falls &amp; rises</title>
<link href="https://paper.example/a?b=1"/><updated>2026-12-24T10:00:00Z</updated><summary>&lt;b&gt;x&lt;/b&gt;</summary></entry></feed>"""


def test_an_exchange_feed():
    (n,) = assign(items(NSE.encode(), "nse.xml"), KNOWN)
    assert (
        n["symbol"] == "INFY"
        and n["title"] == "Infosys Limited has informed the Exchange about Resignation of Auditor"
    )
    assert n["published"] == "2026-12-24T15:51:15+05:30"


def test_a_newspaper_feed_uses_only_unmistakable_names():
    found = assign(items(PAPER.encode(), "paper"), KNOWN)
    assert [n["symbol"] for n in found] == ["SBIN"]  # "Titan" alone could be anything


def test_a_name_that_fits_two_stocks_is_not_used():
    assert simple("Acme Ltd") == "acme" and "acme" not in KNOWN


@pytest.mark.parametrize(
    "xml",
    [
        "not xml",
        '<!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><rss>&b;</rss>',
        '<!DOCTYPE x [<!ENTITY f SYSTEM "file:///etc/passwd">]><rss>&f;</rss>',
        "<rss>" + " " * 5_000_001 + "</rss>",
    ],
)
def test_broken_and_hostile_files_are_refused(xml):
    with pytest.raises(FeedProblem):
        items(xml.encode(), "x")


def test_links_with_other_schemes_are_dropped():
    assert items(NSE.replace("https://nse.example/1.xml", "javascript:alert(1)").encode(), "x") == []


@pytest.mark.parametrize(
    "text", ["Thu, 24 Dec 2026 10:00:00 GMT", "2026-12-24T10:00:00", "24-Dec-2026 10:00:00"]
)
def test_dates_always_have_a_time_zone(text):
    assert when(text).tzinfo is not None


def test_only_https_addresses_are_read(tmp_path):
    (tmp_path / "feeds.txt").write_text(
        "# comment\nhttps://a.example/rss\nhttp://b.example/rss\nfile:///etc/passwd\n"
    )
    assert feeds(tmp_path / "feeds.txt") == ["https://a.example/rss"] and feeds(tmp_path / "none") == []
```


**`tests/contract/imitation.py`**

```python
"""A local imitation of Kite's API, for tests with the REAL `kite` program.

No test needs a login or contacts Zerodha: KITE_API_ROOT points to this process and the token is
invented. Run the contract tests after every `kite upgrade`.
"""

import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

import pytest

BINARY = os.environ.get("KITE_BIN") or shutil.which("kite")
NEEDS_KITE = pytest.mark.skipif(not BINARY, reason="kite is not installed")

HOLDING = {
    "tradingsymbol": "AARON", "exchange": "NSE", "instrument_token": 263681, "isin": "INE721Z01010", "product": "CNC",
    "authorised_quantity": 1,
    "price": 0, "quantity": 1, "used_quantity": 0, "t1_quantity": 0, "realised_quantity": 1, "opening_quantity": 1,
    "collateral_quantity": 0, "collateral_type": "", "discrepancy": False, "average_price": 161, "last_price": 352.95,
    "close_price": 352.35, "pnl": 191.95, "day_change": 0.6, "day_change_percentage": 0.17,
    "mtf": {"quantity": 1000, "used_quantity": 0, "average_price": 100, "value": 100000, "initial_margin": 0},
}  # fmt: skip


ORDER = {
    "order_id": "151220000000000", "exchange_order_id": None, "parent_order_id": None, "status": "COMPLETE", "status_message": None,
    "order_timestamp": "2026-12-24 10:00:00", "exchange_timestamp": None, "variety": "regular", "exchange": "NSE",
    "tradingsymbol": "INFY", "instrument_token": 408065, "order_type": "LIMIT", "transaction_type": "BUY", "validity": "DAY",
    "product": "CNC", "quantity": 1, "disclosed_quantity": 0, "price": 1080, "trigger_price": 0, "average_price": 1079,
    "filled_quantity": 1, "pending_quantity": 0, "cancelled_quantity": 0, "tag": "ss0123456789abcdef", "placed_by": "X",
}  # fmt: skip


TRIGGER = {
    "id": 105099, "user_id": "X", "parent_trigger": None, "type": "single", "created_at": "2026-09-09 15:13:22",
    "updated_at": "2026-09-09 15:15:08", "expires_at": "2027-09-09 12:00:00", "status": "triggered", "meta": None,
    "condition": {"exchange": "NSE", "last_price": 102.6, "tradingsymbol": "RAIN", "trigger_values": [93.7], "instrument_token": 3926273},
    "orders": [{"exchange": "NSE", "tradingsymbol": "RAIN", "product": "CNC", "order_type": "LIMIT", "transaction_type": "SELL",
                "quantity": 7, "price": 92, "result": {"order_result": {"status": "failed", "order_id": "", "rejection_reason": "Not authorised"}}}],
}  # fmt: skip


class Api(BaseHTTPRequestHandler):
    seen: list[tuple[str, dict]] = []
    orders: list[dict] = []
    hang = 0.0
    status, error = 200, None

    def do_GET(self):
        url = urlparse(self.path)
        Api.seen.append((url.path, parse_qs(url.query)))
        if Api.error:
            body = {"status": "error", "message": "test", "error_type": Api.error, "data": None}
        elif url.path.endswith("/5minute"):
            rows = [[f"2026-12-17T09:{m}:00+0530", 100, 110, 95, 105.5, 10] for m in (15, 20)]
            body = {"status": "success", "data": {"candles": rows}}
        elif url.path.startswith("/instruments/historical/"):
            body = {
                "status": "success",
                "data": {"candles": [["2026-12-17T00:00:00+0530", 100, 110, 95, 105.5, 1000]]},
            }
        elif url.path == "/quote/ltp":
            body = {
                "status": "success",
                "data": {"NSE:INFY": {"instrument_token": 408065, "last_price": 1074.35}},
            }
        elif url.path == "/quote/ohlc":
            ohlc = {"open": 1085.8, "high": 1085.9, "low": 1070.9, "close": 1075.8}
            q = {"instrument_token": 408065, "last_price": 1075, "ohlc": ohlc}
            body = {"status": "success", "data": {"NSE:INFY": q, "NSE:NEW": q | {"last_price": 0}}}
        elif url.path == "/gtt/triggers":
            body = {"status": "success", "data": [TRIGGER]}
        elif url.path == "/orders":
            body = {"status": "success", "data": [ORDER]}
        elif url.path == "/user/margins/equity":
            body = {
                "status": "success",
                "data": {"enabled": True, "net": 1, "available": {"live_balance": 99725.05}, "utilised": {}},
            }
        elif url.path == "/portfolio/holdings":
            body = {"status": "success", "data": [HOLDING]}
        else:
            segment = {"enabled": True, "net": 1, "available": {}, "utilised": {}}
            body = {"status": "success", "data": {"equity": segment, "commodity": segment}}
        raw = json.dumps(body).encode()
        self.send_response(Api.status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["content-length"])).decode()
        Api.seen.append((self.path, {}))
        if self.path.startswith("/charges/orders"):
            body = {"status": "success", "data": [{"charges": {"total": 1.5}} for _ in json.loads(raw)]}
        else:
            order = {k: v[0] for k, v in parse_qs(raw).items()}
            Api.orders.append(order | {"path": self.path})
            threading.Event().wait(Api.hang)  # time.sleep is switched off in these tests
            body = {"status": "success", "data": {"order_id": "151220000000000", "trigger_id": 123}}
        if Api.error:
            body = {"status": "error", "message": "test", "error_type": Api.error, "data": None}
        out = json.dumps(body).encode()
        self.send_response(Api.status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *_):
        pass
```


**`tests/contract/conftest.py`**

```python
import threading
from http.server import HTTPServer

import pytest

from scout.collector import kite_cli
from scout.collector.kite_cli import KiteCli
from tests.contract.imitation import BINARY, Api


@pytest.fixture
def kite(tmp_path, monkeypatch):
    Api.seen, Api.orders, Api.status, Api.error, Api.hang = [], [], 200, None, 0.0
    server = HTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = f"http://127.0.0.1:{server.server_port}"
    for key, value in {
        "KITE_API_ROOT": root, "KITE_API_KEY": "invented", "KITE_ACCESS_TOKEN": "invented",
        "KITE_TICKER_URL": "ws://127.0.0.1:1", "KITE_CONFIG": str(tmp_path / "config.json"),
        "XDG_CACHE_HOME": str(tmp_path), "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1",
    }.items():  # fmt: skip
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(kite_cli.time, "sleep", lambda _: None)
    yield KiteCli(BINARY, retries=1)
    server.shutdown()
```


**`tests/contract/test_kite_cli.py`**

```python
"""Do our read commands fit the installed version of `kite`?"""

import json
from datetime import date

import pytest

from scout.collector.kite_cli import KiteError, LoginRequired
from tests.contract.imitation import NEEDS_KITE, Api

pytestmark = NEEDS_KITE


def test_candles(kite):
    assert kite.daily_candles(408065, date(2026, 12, 1), date(2026, 12, 17)) == [
        ("2026-12-17", 100, 110, 95, 105.5, 1000)
    ]
    path, query = Api.seen[-1]
    assert path == "/instruments/historical/408065/day"
    assert query["from"] == ["2026-12-01 00:00:00"] and query["to"] == ["2026-12-17 23:59:59"]


def test_candles_of_five_minutes(kite):
    got = kite.minute_candles(408065, date(2026, 12, 7), date(2026, 12, 17))
    assert [g[0] for g in got] == ["2026-12-17T09:15:00+05:30", "2026-12-17T09:20:00+05:30"]
    assert Api.seen[-1][0] == "/instruments/historical/408065/5minute"


def test_holdings_and_session_check(kite):
    assert kite.holdings()[0]["quantity"] == 1001
    kite.check_session()


def test_instrument_list(kite, tmp_path):
    """The list comes from a fixed public address, so a prepared cache file takes its place."""
    row = {"instrument_token": 408065, "tradingsymbol": "INFY", "name": "INFOSYS", "exchange": "NSE", "expiry": None,
           "strike": None, "tick_size": 0.05, "lot_size": 1, "instrument_type": "EQ", "segment": "NSE"}  # fmt: skip
    (tmp_path / "kite").mkdir()
    (tmp_path / "kite" / "instruments.json").write_text(
        json.dumps([row, row | {"exchange": "BSE", "segment": "BSE"}])
    )
    assert list(kite.nse_equities()) == ["INFY"]


def test_expired_session_asks_for_a_login(kite):
    Api.status, Api.error = 403, "TokenException"
    with pytest.raises(LoginRequired):
        kite.holdings()
    assert len(Api.seen) == 1  # not retried


def test_no_session_asks_for_a_login(kite, monkeypatch):
    monkeypatch.delenv("KITE_ACCESS_TOKEN")
    with pytest.raises(LoginRequired):
        kite.holdings()


def test_rate_limit_is_retried(kite):
    Api.status, Api.error = 429, "NetworkException"
    with pytest.raises(KiteError):
        kite.holdings()
    assert len(Api.seen) == 2


def test_live_prices(kite):
    assert kite.quotes(["INFY", "NEW"]) == [
        {"symbol": "INFY", "price": 1075, "previous_close": 1075.8, "open": 1085.8}
    ]
```


## Test this step

```bash test
.venv/bin/python -m pytest -q tests/unit/test_collector.py tests/unit/test_live.py tests/unit/test_accounts.py tests/unit/test_news.py tests/contract/test_kite_cli.py
```

Expected: `55 passed`. No login is needed. If some are `skipped`, `kite` is not installed or not found.

A stock that was synced has five-minute prices for the graphs of one day and five days, too. `live.sh` keeps today's graph moving, and asks first for the hours that it missed.

## Try it with your account

This reads real data and changes nothing. Only you can sign in, in your own terminal:

```bash
kite auth login
.venv/bin/python -c "
from datetime import date, timedelta
from scout.collector.kite_cli import KiteCli
k = KiteCli()
k.check_session()
print(len(k.holdings()), 'holdings')
infy = k.nse_equities()['INFY']
end = date.today()
print(k.daily_candles(infy['instrument_token'], end - timedelta(days=7), end)[-1])"
```

The first call of the day downloads the list of instruments, about 90 MB. Compare the last candle with the chart in Kite.

Now prove that this part cannot trade:

```bash
.venv/bin/python -c "
from scout.collector.kite_cli import KiteCli
KiteCli()._run(('orders', 'place'))"
```

It ends with `PermissionError: command not allowed: orders place`.

Read a file from Screener.in without storing anything, if you have one:

```bash
	.venv/bin/python -c "
	import pathlib, sys
	from scout.collector.accounts import from_screen
	items, skipped = from_screen(pathlib.Path(sys.argv[1]))
	print(len(items), 'companies; first:', items[0]); print('skipped columns:', skipped)" ~/Downloads/my-screen.csv
```

The sync itself needs the running system. You use it in steps 14 and 16.

## If it fails

| You see | Do this |
|---|---|
| `Run kite auth login` | The session ends at about 06:00 every day. Sign in again |
| `kite is not installed or not on PATH` | `docs/02-install-tools.md`, section 3 |

## Done

```bash
git add . && git commit -m "Step 12: collector"
```
