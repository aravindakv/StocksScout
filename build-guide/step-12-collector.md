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
STOCKS="$(sed -n 's/^STOCKS=//p' .env)"
export INGEST_KEY STOCKS SCOUT_URL="http://localhost:${PORT:-8080}"
exec .venv/bin/python -m scout.collector.sync "$@"
```


The column `Industry` is the sector. A small file reads it, together with the list of large, mid and small caps:

**`data/universe.csv`**

```text
Company Name,Industry,Symbol
Asian Paints,Consumer Durables,ASIANPAINT
Axis Bank,Financial Services,AXISBANK
Bajaj Finance,Financial Services,BAJFINANCE
Bharti Airtel,Telecommunication,BHARTIARTL
Cipla,Healthcare,CIPLA
Dr. Reddy's Laboratories,Healthcare,DRREDDY
HCL Technologies,Information Technology,HCLTECH
HDFC Bank,Financial Services,HDFCBANK
Hindustan Unilever,Fast Moving Consumer Goods,HINDUNILVR
ICICI Bank,Financial Services,ICICIBANK
Infosys,Information Technology,INFY
ITC,Fast Moving Consumer Goods,ITC
Kotak Mahindra Bank,Financial Services,KOTAKBANK
Larsen & Toubro,Construction,LT
Mahindra & Mahindra,Automobile and Auto Components,M&M
Maruti Suzuki,Automobile and Auto Components,MARUTI
Nestle India,Fast Moving Consumer Goods,NESTLEIND
NTPC,Power,NTPC
Power Grid,Power,POWERGRID
Reliance Industries,Oil Gas & Consumable Fuels,RELIANCE
State Bank of India,Financial Services,SBIN
Sun Pharma,Healthcare,SUNPHARMA
Tata Consultancy Services,Information Technology,TCS
Tata Steel,Metals & Mining,TATASTEEL
Titan,Consumer Durables,TITAN
UltraTech Cement,Construction Materials,ULTRACEMCO
Wipro,Information Technology,WIPRO
```


**`scout/collector/classes.py`**

```python
"""Sector and size of each stock, to spread the money.

Sector: the column "Industry" of data/universe.csv. The lists of NSE Indices have it already.
Size: AMFI, the association of the Indian fund houses, ranks all listed companies twice a year. The
first 100 are large caps, the next 150 mid caps, all others small caps. Funds must use this list.
The same list says which of the many papers at NSE are companies, and which are funds or bonds.
"""

import csv
import pathlib
import re
from typing import Any

import openpyxl

SIZES = pathlib.Path("data/sizes.csv")


class ListProblem(Exception):
    """The file cannot be used. The message says why."""


def sectors(universe: pathlib.Path) -> dict[str, str]:
    with universe.open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    found = {r["Symbol"].strip(): (r.get("Industry") or r.get("Sector") or "").strip() for r in rows}
    return {s: name[:80] for s, name in found.items() if len(name) >= 2}


def sizes(path: pathlib.Path) -> dict[str, str]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8-sig") as f:
        return {r["Symbol"].strip(): r["Size"].strip() for r in csv.DictReader(f)}


def known(
    universe: pathlib.Path, listed: set[str], size_file: pathlib.Path | None = None
) -> list[dict[str, Any]]:
    of, size = sectors(universe), sizes(size_file or SIZES)
    return [
        {"symbol": s, "sector": of.get(s), "size": size.get(s)}
        for s in sorted(listed)
        if s in of or s in size
    ]


def read_amfi(path: pathlib.Path) -> dict[str, str]:
    """NSE symbol -> Large, Mid or Small, from AMFI's Excel file."""
    try:
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - whatever is wrong with the file, it is not usable
        raise ListProblem(f"{path.name} is not a readable Excel file ({type(exc).__name__})") from None
    symbol = size = None
    found: dict[str, str] = {}
    for row in book.worksheets[0].iter_rows(values_only=True):
        cells = [re.sub(r"\s+", " ", str(c)).strip() if c is not None else "" for c in row]
        if symbol is None or size is None:
            low = [c.lower() for c in cells]
            symbol = next((i for i, c in enumerate(low) if c.startswith("nse symbol")), None)
            size = next((i for i, c in enumerate(low) if c.startswith("categori")), None)
            continue
        name = cells[size].split(" ")[0].title() if size < len(cells) else ""
        if name in ("Large", "Mid", "Small") and re.fullmatch(r"[A-Z0-9&\-]{2,30}", cells[symbol]):
            found[cells[symbol]] = name
    book.close()
    count = {n: list(found.values()).count(n) for n in ("Large", "Mid", "Small")}
    # A few companies are listed on BSE only, so fewer than 100 and 150 are normal.
    if not 80 <= count["Large"] <= 100 or not 120 <= count["Mid"] <= 150 or not count["Small"]:
        raise ListProblem(f"{path.name} does not look like AMFI's list: it has {count}")
    return found


def write_sizes(found: dict[str, str], path: pathlib.Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Symbol", "Size"])
        w.writerows(found.items())  # AMFI's order: the most valuable company first


def in_order(symbols: set[str], mine: list[str], size_file: pathlib.Path | None = None) -> list[str]:
    """Your own list first, then the largest companies, so that what matters most is there soonest."""
    ranked = [*mine, *sizes(size_file or SIZES)]
    return [s for s in dict.fromkeys(ranked) if s in symbols] + sorted(symbols - set(ranked))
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
Add only feeds that are offered for automatic reading. The one of the National Stock Exchange has its
own program, scripts/download.sh news, which asks once an hour at most.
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


Your own trades, for the tax:

**`scout/collector/trades.py`**

```python
"""Your own trades, from the tradebook of Zerodha Console: Reports, Tradebook, segment Equity, CSV.

One file covers at most a year, so download one for each year since your first purchase. Reading a file
twice does no harm. Only the date, the number of shares and the price are used, for the tax.
"""

import csv
import pathlib
import re
from datetime import date
from typing import Any

NEEDED = {"symbol", "trade_date", "segment", "trade_type", "quantity", "price", "trade_id"}
SERIES = re.compile(r"-(BE|BZ|BL|SM|ST|T0)$")  # INFY-BE is the same share as INFY


class TradebookProblem(Exception):
    """The file cannot be used. The message says why."""


def read(path: pathlib.Path) -> list[dict[str, Any]]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        reader.fieldnames = [re.sub(r"\W+", "_", h.strip().lower()) for h in reader.fieldnames or []]
        if missing := NEEDED - set(reader.fieldnames):
            raise TradebookProblem(
                f"the columns {', '.join(sorted(missing))} are missing. Is this the CSV of the tradebook?"
            )
        out = []
        for n, r in enumerate(reader, 2):
            if r["segment"].strip().upper() != "EQ":
                continue
            try:
                out.append(
                    {
                        "trade_id": r["trade_id"].strip(),
                        "symbol": SERIES.sub("", r["symbol"].strip().upper()),
                        "day": str(date.fromisoformat(r["trade_date"].strip()[:10])),
                        "side": r["trade_type"].strip().lower(),
                        "quantity": float(r["quantity"]),
                        "price": float(r["price"]),
                    }
                )
            except ValueError as exc:
                raise TradebookProblem(
                    f"line {n} cannot be read ({exc}). Use the file as downloaded: a spreadsheet program changes dates"
                ) from None
    if not out:
        raise TradebookProblem("there are no trades of the segment EQ in it")
    return out
```


**`scout/collector/imports.py`**

```python
"""Imports company accounts, news, your trades and the sizes of companies.

scripts/import.sh accounts screen.csv                      a screen exported from Screener.in
scripts/import.sh accounts Infosys.xlsx --symbol INFY      the Excel file of one company
scripts/import.sh news announcements.xml                   a feed that you saved in your browser
scripts/import.sh news                                     the feeds listed in data/feeds.txt
scripts/import.sh trades tradebook-*.csv                   your trades from Zerodha Console, for the tax
scripts/import.sh sizes AverageMarketCap.xlsx              AMFI's list of large, mid and small caps
"""

import argparse
import csv
import pathlib
import sys
from urllib.parse import urlsplit

import structlog

from scout.collector import accounts, news, trades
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


def import_trades(scout: Scout, files: list[pathlib.Path]) -> int:
    failed = 0
    for path in files:
        try:
            items = trades.read(path)
        except (trades.TradebookProblem, OSError, UnicodeDecodeError) as exc:
            log.error("not_imported", file=path.name, reason=str(exc))
            failed = 1
            continue
        new = sum(
            scout.call("PUT", "/trades", items[i : i + 3000])["new"] for i in range(0, len(items), 3000)
        )
        days = [i["day"] for i in items]
        log.info(
            "trades_imported", file=path.name, trades=len(items), new=new, first=min(days), last=max(days)
        )
    return failed


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("what", choices=["accounts", "news", "trades", "sizes"])
    parser.add_argument("files", nargs="*", type=pathlib.Path)
    parser.add_argument("--symbol", help="NSE symbol, for the Excel file of one company")
    args = parser.parse_args()
    configure_logging("import")
    if args.what != "news" and not args.files:
        sys.exit("Name at least one file.")
    scout = from_environment()
    if args.what == "accounts":
        return import_accounts(scout, args.files, args.symbol)
    if args.what == "trades":
        return import_trades(scout, args.files)
    if args.what == "sizes":
        from scout.collector.downloads import classes, use_sizes

        try:
            return use_sizes(scout, args.files[0])
        except (classes.ListProblem, OSError) as exc:
            sys.exit(str(exc))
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


The downloads. The first file asks a free service for company accounts and writes them as `my-screen.csv`. The second one also gets NSE's announcements and AMFI's list of sizes:

**`scout/collector/fundamentals.py`**

```python
"""Company accounts from IndianAPI (https://indianapi.in), written in the form of a Screener.in export.

Screener.in has no interface for programs and exports whole screens only in its paid plan, so this uses a
service that is made for programs and has a free plan of 500 requests a month. One stock is one request.

The figures come from two places: ready-made ratios, and yearly statements from which the rest is
calculated. A figure that is not there stays empty. It is never estimated.
"""

import csv
import json
import pathlib
import time
from collections.abc import Callable, Iterable
from datetime import date
from typing import Any

import httpx

from scout.collector.accounts import growth, number

URL = "https://stock.indianapi.in/stock"
PAUSE = 1.2  # seconds between two requests
COLUMNS = (  # as Screener.in calls them, so that scripts/import.sh accounts reads the file unchanged
    "Market Capitalization", "Price to Earning", "Return on equity", "Return on capital employed",
    "Debt to equity", "Interest Coverage Ratio", "Sales growth 3Years", "Profit growth 3Years",
    "YOY Quarterly sales growth", "YOY Quarterly profit growth", "Dividend yield", "Promoter holding",
)  # fmt: skip
RATIOS = {
    "Market Capitalization": ("marketCap",),
    "Price to Earning": (
        "pPerEBasicExcludingExtraordinaryItemsTTM",
        "pPerEIncludingExtraordinaryItemsTTM",
        "pPerEExcludingExtraordinaryItemsMostRecentFiscalYear",
    ),
    "Dividend yield": ("currentDividendYieldCommonStockPrimaryIssueLTM",),
}


class ServiceProblem(Exception):
    """The service cannot be used now. Further requests would fail as well."""


class NotThisCompany(Exception):
    """The service searches by name and found another company, or none."""


class IndianApi:
    def __init__(self, client: httpx.Client, key: str, sleep: Callable[[float], None] = time.sleep) -> None:
        self.client, self.key, self.sleep, self.asked = client, key, sleep, False

    def stock(self, symbol: str) -> dict[str, Any]:
        for wait in (20, 60, None):
            if self.asked:
                self.sleep(PAUSE)
            self.asked = True
            try:
                # No redirects: the key must not travel to another address.
                r = self.client.get(
                    URL, params={"name": symbol}, headers={"x-api-key": self.key}, follow_redirects=False
                )
            except httpx.HTTPError as exc:
                raise ServiceProblem(f"indianapi.in is not reachable ({type(exc).__name__})") from None
            if r.status_code in (429, 503) and wait:
                self.sleep(wait)
                continue
            break
        if r.status_code in (400, 401, 403):
            raise ServiceProblem("indianapi.in does not accept the key. Check INDIANAPI_KEY in .env")
        if r.status_code == 429:
            raise ServiceProblem("indianapi.in says that the limit of your plan is reached")
        if r.status_code == 404 and "endpoint" not in r.text.lower():
            raise NotThisCompany("not found")
        if r.status_code != 200:
            raise ServiceProblem(f"indianapi.in answered {r.status_code}")
        try:
            body = r.json()
        except ValueError:
            raise ServiceProblem("indianapi.in sent something else than JSON") from None
        if not isinstance(body, dict) or body.get("error"):
            raise NotThisCompany(str(body.get("error") if isinstance(body, dict) else "no answer")[:100])
        return body


def flat(items: Any) -> dict[str, float]:
    """[{"key": "marketCap", "value": "123"}, …] as a dictionary, without what is not a number."""
    if not isinstance(items, list):
        return {}
    pairs = ((i.get("key"), number(i.get("value"))) for i in items if isinstance(i, dict))
    return {str(k): v for k, v in pairs if k and v is not None and v == v}


def statements(body: dict[str, Any], kind: str) -> list[tuple[str, dict[str, float]]]:
    """The yearly or quarterly statements, oldest first, each as one dictionary."""
    found = {}
    for s in body.get("financials") or []:
        if isinstance(s, dict) and str(s.get("Type", "")).lower() == kind and s.get("EndDate"):
            parts = s.get("stockFinancialMap") or {}
            found[str(s["EndDate"])[:10]] = flat(parts.get("BAL")) | flat(parts.get("INC"))
    return sorted(found.items())


def first(values: dict[str, float], *names: str) -> float | None:
    return next((values[n] for n in names if n in values), None)


def promoters(body: dict[str, Any]) -> float | None:
    """The latest percentage in the group “Promoter” of the shareholding."""
    for group in body.get("shareholding") or []:
        if (
            isinstance(group, dict)
            and "promoter" in str(group.get("categoryName") or group.get("displayName")).lower()
        ):
            dated = [c for c in group.get("categories") or [] if isinstance(c, dict) and c.get("holdingDate")]
            if dated:
                return number(max(dated, key=lambda c: str(c["holdingDate"])).get("percentage"))
    return None


def change(new: float | None, old: float | None) -> float | None:
    """Undefined if the older value is a loss, because a percentage would then mean nothing."""
    return (new / old - 1) * 100 if new is not None and old is not None and old > 0 else None


def read(body: dict[str, Any], symbol: str) -> dict[str, Any]:
    profile = body.get("companyProfile") or {}
    code = str(profile.get("exchangeCodeNse") or "").strip().upper()
    if code != symbol:
        raise NotThisCompany(f"the service answered with {code or 'a company without an NSE symbol'}")
    ratios: dict[str, float] = {}
    for group in (body.get("keyMetrics") or {}).values():
        ratios |= flat(group)
    figures: dict[str, float | None] = {name: first(ratios, *keys) for name, keys in RATIOS.items()}

    years = [v for _, v in statements(body, "annual")]
    if years:
        sales = [first(y, "TotalRevenue", "Revenue") for y in years]
        profit = [first(y, "NetIncome") for y in years]
        figures["Sales growth 3Years"] = growth(sales, 3)
        figures["Profit growth 3Years"] = growth(profit, 3)
        y = years[-1]
        own, debt = first(y, "TotalEquity"), first(y, "TotalDebt")
        before = first(y, "NetIncomeBeforeTaxes", "OperatingIncome")
        interest = first(y, "InterestExpense", "InterestInc(Exp)Net-Non-OpTotal", "InterestExpenseNet")
        if own and own > 0:
            figures["Return on equity"] = None if profit[-1] is None else profit[-1] / own * 100
            figures["Debt to equity"] = None if debt is None else debt / own
            if debt is not None and (work := first(y, "OperatingIncome")) is not None:
                figures["Return on capital employed"] = work / (own + debt) * 100
        if before is not None and interest and "NetIncomeBeforeTaxes" in y:
            figures["Interest Coverage Ratio"] = (before + abs(interest)) / abs(interest)

    quarters = dict(statements(body, "interim"))
    if quarters:
        end = max(quarters)
        now, ago = quarters[end], quarters.get(f"{int(end[:4]) - 1}{end[4:]}", {})
        figures["YOY Quarterly sales growth"] = change(
            first(now, "TotalRevenue", "Revenue"), first(ago, "TotalRevenue", "Revenue")
        )
        figures["YOY Quarterly profit growth"] = change(first(now, "NetIncome"), first(ago, "NetIncome"))
    figures["Promoter holding"] = promoters(body)
    data = {c: round(v, 2) for c in COLUMNS if (v := figures.get(c)) is not None}
    return {"name": str(body.get("companyName") or symbol), "data": data}


class Memory:
    """What was downloaded when, so that an interrupted run continues and no request is spent twice."""

    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        try:
            self.all: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            self.all = {"stocks": {}, "requests": {}}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_suffix(".part")
        part.write_text(json.dumps(self.all, ensure_ascii=False), encoding="utf-8")
        part.replace(self.path)

    def used(self, today: date) -> int:
        return int(self.all["requests"].get(f"{today:%Y-%m}", 0))

    def count(self, today: date) -> None:
        self.all["requests"][f"{today:%Y-%m}"] = self.used(today) + 1
        self.save()  # before the request, so that a crash cannot hide it

    def known(self, symbol: str) -> bool:
        return symbol in self.all["stocks"]

    def older_than(self, symbol: str, today: date, days: int) -> bool:
        s = self.all["stocks"].get(symbol)
        return s is None or (today - date.fromisoformat(s["day"])).days >= days

    def keep(self, symbol: str, today: date, company: dict[str, Any] | None) -> None:
        before = self.all["stocks"].get(symbol, {}).get("company")
        self.all["stocks"][symbol] = {"day": str(today), "company": company or before}
        self.save()

    def companies(self, symbols: Iterable[str]) -> dict[str, dict[str, Any]]:
        known = {s: (self.all["stocks"].get(s) or {}).get("company") for s in symbols}
        return {s: c for s, c in known.items() if c and c["data"]}


def write_screen(path: pathlib.Path, companies: dict[str, dict[str, Any]]) -> int:
    if companies:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["Name", "NSE Code", *COLUMNS])
            for symbol, c in sorted(companies.items()):
                w.writerow([c["name"], symbol, *(c["data"].get(x, "") for x in COLUMNS)])
    return len(companies)
```


**`scout/collector/downloads.py`**

```python
"""Downloads what the web page needs beside Kite, from free services, and imports it.

scripts/download.sh news        NSE's announcements  -> data/downloads/Online_announcements.xml
scripts/download.sh accounts    company accounts     -> data/downloads/my-screen.csv
scripts/download.sh sizes       large, mid and small caps from AMFI -> data/sizes.csv
scripts/download.sh all         all three; what is still fresh is not downloaded again
scripts/download.sh accounts --show INFY    what the service knows about one stock, stores nothing

Each source is asked rarely and under this program's own name. If a site refuses, the program stops and
says so. It does not pretend to be a browser: save the file by hand then, and use scripts/import.sh.
"""

import argparse
import json
import os
import pathlib
import sys
import time
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import structlog

from scout.collector import classes, fundamentals
from scout.collector.imports import import_accounts, import_news
from scout.collector.sync import Scout, explain_errors, from_environment, read_universe
from scout.common.service import configure_logging

log = structlog.get_logger()
IST = ZoneInfo("Asia/Kolkata")
FOLDER = pathlib.Path("data/downloads")
UNIVERSE = pathlib.Path("data/universe.csv")
AGENT = "stock-scout/1.0 (personal use, one computer)"
NEWS_URL = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
NEWS_EVERY = timedelta(minutes=55)
SIZE_URLS = (
    "https://portal.amfiindia.com/spages/AverageMarketCapitalization{day}.xlsx",
    "https://www.amfiindia.com/Themes/Theme1/downloads/AverageMarketCapitalization{day}.xlsx",
)
SIZE_EVERY = timedelta(days=1)  # AMFI publishes in January and July; until then, ask once a day at most
MAX_BYTES = 20_000_000


class DownloadProblem(Exception):
    """Nothing was downloaded. The message says why."""


def fetch(url: str, client: httpx.Client) -> bytes | None:
    """The content, or None if there is no such file."""
    try:
        with client.stream("GET", url) as r:
            if r.status_code == 404:
                return None
            if r.status_code != 200:
                raise DownloadProblem(
                    f"{r.url.host} answered {r.status_code}. Open the address in your browser and save the file"
                )
            parts, size = [], 0
            for part in r.iter_bytes():
                parts.append(part)
                size += len(part)
                if size > MAX_BYTES:
                    raise DownloadProblem(f"the file from {r.url.host} is larger than expected")
            return b"".join(parts)
    except httpx.HTTPError as exc:
        raise DownloadProblem(f"{httpx.URL(url).host} is not reachable ({type(exc).__name__})") from None


def new_client() -> httpx.Client:
    return httpx.Client(timeout=60, follow_redirects=True, headers={"user-agent": AGENT})


def fresh(path: pathlib.Path, age: timedelta) -> bool:
    return path.exists() and time.time() - path.stat().st_mtime < age.total_seconds()


def store(path: pathlib.Path, content: bytes) -> None:
    """Either the whole new file or the old one, never half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(path.suffix + ".part")
    part.write_bytes(content)
    part.replace(path)


# ---------- announcements ----------
def news(scout: Scout, client: httpx.Client) -> int:
    path = FOLDER / "Online_announcements.xml"
    if fresh(path, NEWS_EVERY):
        log.info("still_fresh", file=str(path), hint="NSE is asked once an hour at most")
    else:
        content = fetch(NEWS_URL, client)
        if not content or b"<rss" not in content[:2000]:
            raise DownloadProblem("NSE did not send its feed. Save it with your browser instead")
        store(path, content)
        log.info("downloaded", file=str(path), kilobytes=len(content) // 1000)
    # Also a file from before: the database can be newer than the file.
    return import_news(scout, [path], pathlib.Path("data/feeds.txt"), UNIVERSE)


# ---------- sizes ----------
def half_years(today: date) -> Iterable[date]:
    """The ends of the last two half-years. The newest list appears some days after its end."""
    ends = [date(y, m, d) for y in (today.year, today.year - 1) for m, d in ((12, 31), (6, 30))]
    return [e for e in ends if e < today][:2]


def find_sizes(client: httpx.Client, today: date) -> pathlib.Path:
    """The newest list: from the folder if it is there, otherwise from AMFI."""
    for end in half_years(today):
        path = FOLDER / f"AverageMarketCapitalization{end:%d%b%Y}.xlsx"
        asked = path.with_suffix(".not-yet")
        if not path.exists():
            if fresh(asked, SIZE_EVERY):
                continue
            for url in SIZE_URLS:
                if content := fetch(url.format(day=f"{end:%d%b%Y}"), client):
                    store(path, content)
                    break
            else:
                store(asked, b"")
                log.info("not_published_yet", half_year_until=str(end))
                continue
        return path
    raise DownloadProblem(
        "AMFI's list was not found. Download the Excel file from amfiindia.com, "
        "“Categorisation of Stocks”, and import it: scripts/import.sh sizes FILE.xlsx"
    )


def sizes(scout: Scout, client: httpx.Client, today: date) -> int:
    return use_sizes(scout, find_sizes(client, today))


def try_to_get_sizes() -> None:
    """For the sync, which needs the list to know all companies. Without it, the sync goes on with yours."""
    try:
        with new_client() as client:
            classes.write_sizes(
                classes.read_amfi(find_sizes(client, datetime.now(IST).date())), classes.SIZES
            )
    except (DownloadProblem, classes.ListProblem, OSError) as exc:
        log.warning("no_list_of_companies", reason=str(exc))


def use_sizes(scout: Scout, path: pathlib.Path) -> int:
    found = classes.read_amfi(path)
    classes.write_sizes(found, classes.SIZES)
    mine = {s["symbol"] for s in scout.call("GET", "/sync-state")}
    items = classes.known(UNIVERSE, mine)
    if items:
        scout.call("PUT", "/classes", items)
    log.info(
        "sizes_imported",
        file=path.name,
        your_stocks=len([i for i in items if i["size"]]),
        size_not_known=sorted(mine - found.keys())[:20],
    )
    return 0


# ---------- accounts ----------
def accounts(
    scout: Scout, client: httpx.Client, key: str, today: date, *, older_than: int | None, budget: int,
    sleep: Callable[[float], None] = time.sleep,
) -> int:  # fmt: skip
    wanted = classes.in_order(
        {s["symbol"] for s in scout.call("GET", "/sync-state")}, read_universe(UNIVERSE)
    )
    if older_than is None:  # with more stocks than requests in a month, a quarter must be enough
        older_than = 30 if len(wanted) <= budget else 90
    memory = fundamentals.Memory(FOLDER / "accounts.json")
    api = fundamentals.IndianApi(client, key, sleep=sleep)
    due = [s for s in wanted if memory.older_than(s, today, older_than)]
    due.sort(key=memory.known)  # what was never asked comes first; otherwise the largest companies
    empty = stopped = 0
    for n, symbol in enumerate(due, 1):
        if memory.used(today) >= budget:
            log.warning("monthly_budget_used", requests=budget, left_for_next_month=len(due) - n + 1)
            break
        memory.count(today)
        try:
            company = fundamentals.read(api.stock(symbol), symbol)
        except fundamentals.NotThisCompany as exc:
            log.warning("skipped", symbol=symbol, reason=str(exc))
            memory.keep(symbol, today, None)  # asking again tomorrow would cost a request for the same answer
            continue
        except fundamentals.ServiceProblem as exc:
            log.error("stopped", reason=str(exc))
            stopped = 1
            break
        empty = 0 if company["data"] else empty + 1
        memory.keep(symbol, today, company)
        if empty == 3:  # do not spend the month's requests on answers that this program cannot read
            log.error(
                "stopped", reason="three answers without figures. See: scripts/download.sh accounts --show"
            )
            stopped = 1
            break
        if n % 25 == 0 or n == len(due):
            log.info("progress", done=n, of=len(due), requests_this_month=memory.used(today))
    path = FOLDER / "my-screen.csv"
    if not (count := fundamentals.write_screen(path, memory.companies(wanted))):
        log.warning("no_accounts", hint="nothing was stored")
        return 1
    log.info("written", file=str(path), companies=count)
    return import_accounts(scout, [path], None) or stopped


def show(client: httpx.Client, key: str, symbol: str) -> int:
    answer = fundamentals.IndianApi(client, key).stock(symbol)
    store(FOLDER / f"{symbol}.json", json.dumps(answer, indent=1, ensure_ascii=False).encode())
    company = fundamentals.read(answer, symbol)
    print(f"{company['name']}: {len(company['data'])} figures")
    for name in fundamentals.COLUMNS:
        print(f"  {name:32} {company['data'].get(name, 'not found')}")
    print(f"The whole answer is in {FOLDER / f'{symbol}.json'}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("what", choices=["news", "accounts", "sizes", "all"])
    parser.add_argument("--show", metavar="SYMBOL", help="only show the accounts of one stock")
    parser.add_argument("--older-than", type=int, metavar="DAYS", help="refresh accounts after")
    parser.add_argument("--budget", type=int, default=450, help="most requests for accounts in a month")
    args = parser.parse_args()
    configure_logging("download")
    key, today = os.environ.get("INDIANAPI_KEY", "").strip(), datetime.now(IST).date()
    jobs: dict[str, Callable[[], int]] = {}
    with new_client() as client:
        if args.what in ("accounts", "all") and not key:
            hint = (
                "get a free key at https://indianapi.in and write it into .env: INDIANAPI_KEY=… "
                "(with scripts/alone.py: export INDIANAPI_KEY=…)"
            )
            if args.what == "accounts":
                sys.exit(hint)
            log.warning("accounts_skipped", hint=hint)
        if args.show:
            return show(client, key, args.show.upper())
        scout = from_environment()
        if args.what in ("sizes", "all"):
            jobs["sizes"] = lambda: sizes(scout, client, today)
        if args.what in ("accounts", "all") and key:
            jobs["accounts"] = lambda: accounts(
                scout, client, key, today, older_than=args.older_than, budget=args.budget
            )
        if args.what in ("news", "all"):
            jobs["news"] = lambda: news(scout, client)
        failed = 0
        for name, job in jobs.items():  # one source that fails does not stop the others
            try:
                failed |= job()
            except (DownloadProblem, classes.ListProblem, fundamentals.ServiceProblem) as exc:
                log.error("not_downloaded", what=name, reason=str(exc))
                failed = 1
        return failed


if __name__ == "__main__":
    explain_errors(main)
```


**`scripts/download.sh`**

```bash
#!/usr/bin/env bash
# Downloads announcements, company accounts and the list of large, mid and small caps, and imports them.
set -euo pipefail
cd "$(dirname "$0")/.."
INGEST_KEY="$(sed -n 's/^INGEST_KEY=//p' .env)"
INDIANAPI_KEY="$(sed -n 's/^INDIANAPI_KEY=//p' .env)"
PORT="$(sed -n 's/^PORT=//p' .env)"
export INGEST_KEY INDIANAPI_KEY SCOUT_URL="http://localhost:${PORT:-8080}"
exec .venv/bin/python -m scout.collector.downloads "${@:---help}"
```


```bash
chmod +x scripts/sync.sh scripts/live.sh scripts/import.sh scripts/download.sh
```

The tests use your real `kite` program, but send it to an imitation of Kite's API on your own computer:

**`tests/unit/test_collector.py`**

```python
"""The collector with a scripted `kite`. tests/contract runs the same calls against the real program."""

import json
import stat
import sys
from datetime import date, datetime

import httpx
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


LISTED = {
    s: {"name": s, "instrument_token": i} for i, s in enumerate(["AAA", "BIG", "MID", "GOLDFUND", "BOND"])
}


@pytest.fixture
def lists(tmp_path, monkeypatch):
    (tmp_path / "u.csv").write_text("Symbol\nAAA\nGONE\n")
    monkeypatch.setattr(sync.classes, "SIZES", tmp_path / "sizes.csv")
    return tmp_path


def test_all_companies_but_no_funds_and_bonds(lists):
    sync.classes.write_sizes({"BIG": "Large", "MID": "Mid", "ONLYBSE": "Small"}, sync.classes.SIZES)
    # The own list first, then by value. GONE and ONLYBSE are not traded at NSE.
    assert sync.choose(lists / "u.csv", LISTED, "all") == ["AAA", "BIG", "MID"]
    assert sync.choose(lists / "u.csv", LISTED, "list") == ["AAA"]


def test_the_list_of_companies_is_fetched_once_and_its_absence_does_no_harm(lists, monkeypatch):
    from scout.collector import downloads

    asked = []

    def client():
        return httpx.Client(transport=httpx.MockTransport(lambda r: asked.append(r) or httpx.Response(403)))

    monkeypatch.setattr(downloads, "new_client", client)
    monkeypatch.setattr(downloads, "FOLDER", lists / "dl")
    assert sync.choose(lists / "u.csv", LISTED, "all") == ["AAA"] and len(asked) == 1
    assert sync.choose(lists / "u.csv", LISTED, "list") == ["AAA"] and len(asked) == 1


def test_the_sync_begins_with_the_most_important(lists, monkeypatch):
    sync.classes.write_sizes({"MID": "Large", "BIG": "Mid"}, sync.classes.SIZES)
    order = []

    class Kite(FakeKite):
        def check_session(self): ...
        def holdings(self):
            return []

        def nse_equities(self):
            return LISTED

        def minute_candles(self, *_):
            return []

    class Both(FakeScout):
        def call(self, method, path, body=None):
            if path == "/instruments":
                self.stocks = [
                    {"symbol": i["symbol"], "instrument_token": i["instrument_token"], "last_date": None}
                    for i in body
                ]
            return sorted(self.stocks, key=lambda s: s["symbol"]) if method == "GET" else None

        def put_candles(self, symbol, mode, rows):
            order.append(symbol)
            return "ok"

    assert sync.sync(Kite(), Both(), lists / "u.csv", date(2026, 12, 24), "all") == 0
    assert order == ["AAA", "MID", "BIG"]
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


**`tests/unit/test_classes.py`**

```python
import openpyxl
import pytest

from scout.collector import classes, trades

HEAD = ["Sr. No.", "Company name", "ISIN", "BSE Symbol", "BSE 6 month Avg", "NSE Symbol", "NSE 6 month Avg", "MSEI Symbol",
        "MSEI 6 month Avg", "Average of All Exchanges (Rs. Cr.)", "Categorization as per SEBI Circular dated Oct 6, 2017"]  # fmt: skip


def amfi(path, n=600, head=HEAD):
    """Built like the list of 30 June 2026: a title, a header, then one row for each company."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(
        ["Average Market Capitalization of listed companies during the six months ended 30 June 2026"]
    )
    sheet.append(head)
    for i in range(1, n + 1):
        code = f"S{i}" if i % 40 else None  # some are on BSE only
        size = "Large Cap" if i <= 100 else "Mid Cap" if i <= 250 else "Small Cap"
        sheet.append([i, f"Company {i}", f"INE{i:09d}", f"B{i}", 1, code, 1, "-", None, 1, size])
    book.save(path)
    return path


def test_reads_amfis_list(tmp_path):
    found = classes.read_amfi(amfi(tmp_path / "a.xlsx"))
    assert (found["S1"], found["S101"], found["S251"]) == ("Large", "Mid", "Small") and "S40" not in found


def test_refuses_what_is_not_the_list(tmp_path):
    (tmp_path / "x.xlsx").write_text("<html>")
    for path in (
        tmp_path / "x.xlsx",
        amfi(tmp_path / "b.xlsx", n=50),
        amfi(tmp_path / "c.xlsx", head=["a"] * 11),
    ):
        with pytest.raises(classes.ListProblem):
            classes.read_amfi(path)


def test_sector_and_size_are_joined(tmp_path):
    u, s = tmp_path / "u.csv", tmp_path / "s.csv"
    u.write_text(
        "Company Name,Industry,Symbol,Series,ISIN Code\nInfosys,Information Technology,INFY,EQ,X\nY,,YY,EQ,X\n"
    )
    classes.write_sizes({"INFY": "Large", "ZZ": "Small"}, s)
    assert classes.known(u, {"INFY", "YY"}, s) == [
        {"symbol": "INFY", "sector": "Information Technology", "size": "Large"}
    ]
    assert classes.known(u, {"INFY"}, tmp_path / "none.csv")[0]["size"] is None


def test_the_example_list_has_sectors():
    assert len(classes.sectors(classes.pathlib.Path("data/universe.csv"))) >= 25


BOOK = """symbol,isin,trade_date,exchange,segment,series,trade_type,auction,quantity,price,trade_id,order_id,order_execution_time
INFY,INE009A01021,2025-03-03,NSE,EQ,EQ,buy,false,10.000000,1500.500000,123,9,2025-03-03T10:00:00
TATASTEEL-BE,INE081A01020,2025-04-03,NSE,EQ,BE,sell,false,5,150,124,9,2025-04-03T10:00:00
NIFTY25APRFUT,,2025-04-03,NSE,FO,,sell,false,50,23000,125,9,2025-04-03T10:00:00
"""


def test_reads_the_tradebook(tmp_path):
    p = tmp_path / "t.csv"
    p.write_text(BOOK)
    a, b = trades.read(p)
    assert a == {
        "trade_id": "123",
        "symbol": "INFY",
        "day": "2025-03-03",
        "side": "buy",
        "quantity": 10,
        "price": 1500.5,
    }
    assert (b["symbol"], b["side"]) == ("TATASTEEL", "sell")


def test_explains_a_tradebook_that_cannot_be_used(tmp_path):
    p = tmp_path / "t.csv"
    for text, reason in (
        ("a,b\n1,2\n", "columns"),
        (BOOK.replace("2025-03-03,", "03/03/25,"), "line 2"),
        (BOOK.replace(",EQ,", ",MF,"), "no trades"),
    ):
        p.write_text(text)
        with pytest.raises(trades.TradebookProblem, match=reason):
            trades.read(p)
```


**`tests/unit/test_downloads.py`**

```python
"""The downloads against imitations of the three services. Nothing here goes to the internet."""

import json
from datetime import date

import httpx
import pytest

from scout.collector import downloads, fundamentals
from scout.collector.accounts import from_screen
from tests.unit.test_classes import amfi

TODAY = date(2027, 1, 4)


def statement(end, kind, sales, profit, **more):
    inc = {
        "TotalRevenue": sales,
        "NetIncome": profit,
        "OperatingIncome": profit * 1.5,
        "NetIncomeBeforeTaxes": profit * 1.4,
    }
    bal = {"TotalEquity": 1000, "TotalDebt": 250}
    return {
        "EndDate": end, "Type": kind,
        "stockFinancialMap": {k: [{"key": n, "value": str(v)} for n, v in d.items()] for k, d in (("INC", inc | more), ("BAL", bal))},
    }  # fmt: skip


def answer(symbol, **change):
    return {
        "companyName": f"{symbol} Ltd", "industry": "x", "companyProfile": {"exchangeCodeNse": symbol},
        "keyMetrics": {"priceandVolume": [{"key": "marketCap", "value": "5000"}],
                       "valuation": [{"key": "pPerEBasicExcludingExtraordinaryItemsTTM", "value": "21.5"}, {"key": "x", "value": None}]},
        "financials": [
            *(statement(f"{y}-03-31", "Annual", 1000 * 1.1 ** (y - 2022), 100 * 1.2 ** (y - 2022), InterestExpense=14) for y in range(2022, 2027)),
            statement("2025-09-30", "Interim", 200, 20), statement("2026-09-30", "Interim", 250, 30),
        ],
        "shareholding": [{"categoryName": "Promoter", "categories": [{"holdingDate": "2026-06-30", "percentage": "51.2"},
                                                                    {"holdingDate": "2026-09-30", "percentage": "50.1"}]}],
    } | change  # fmt: skip


class Scout:
    def __init__(self, *symbols):
        self.symbols, self.sent = symbols, {}

    def call(self, method, path, body=None):
        if method == "GET":
            return [{"symbol": s, "name": ""} for s in self.symbols]
        self.sent[path] = body
        return {"new": len(body), "stored": len(body)}


@pytest.fixture
def folder(tmp_path, monkeypatch):
    (tmp_path / "universe.csv").write_text(
        "Company Name,Industry,Symbol\nA,Power,AAA\nB,Healthcare,BBB\nC,Power,CCC\n"
    )
    monkeypatch.setattr(downloads, "FOLDER", tmp_path / "dl")
    monkeypatch.setattr(downloads, "UNIVERSE", tmp_path / "universe.csv")
    monkeypatch.setattr(downloads.classes, "SIZES", tmp_path / "sizes.csv")
    return tmp_path


def client(handler):
    seen = []

    def handle(request):
        seen.append(request)
        return handler(request)

    return httpx.Client(transport=httpx.MockTransport(handle), headers={"user-agent": downloads.AGENT}), seen


def accounts(scout, c, **kw):
    options = {"older_than": 30, "budget": 450, "sleep": lambda _: None} | kw
    return downloads.accounts(scout, c, "secret", TODAY, **options)


def test_figures_by_hand():
    d = fundamentals.read(answer("AAA"), "AAA")["data"]
    assert (d["Market Capitalization"], d["Price to Earning"], d["Promoter holding"]) == (5000, 21.5, 50.1)
    assert (d["Sales growth 3Years"], d["Profit growth 3Years"], d["Debt to equity"]) == (10, 20, 0.25)
    profit = 100 * 1.2**4
    assert d["Return on equity"] == round(profit / 10, 2) and d["Return on capital employed"] == round(
        profit * 1.5 / 12.5, 2
    )
    assert d["Interest Coverage Ratio"] == round((profit * 1.4 + 14) / 14, 2)
    assert (d["YOY Quarterly sales growth"], d["YOY Quarterly profit growth"]) == (25, 50)
    assert "Dividend yield" not in d  # not in the answer, so not in the file


def test_another_company_is_never_taken():
    with pytest.raises(fundamentals.NotThisCompany):
        fundamentals.read(answer("AAAPOWER"), "AAA")


def test_writes_the_file_that_the_importer_reads(folder):
    scout = Scout("AAA", "BBB", "CCC")
    c, seen = client(
        lambda r: httpx.Response(
            200, json=answer("AAA") if r.url.params["name"] == "AAA" else {"error": "Stock not found"}
        )
    )
    assert accounts(scout, c) == 0
    items, skipped = from_screen(folder / "dl" / "my-screen.csv")
    assert [i["symbol"] for i in items] == ["AAA"] and skipped == [] and items[0]["data"]["acc_pe"] == 21.5
    assert scout.sent["/accounts"] == items and len(seen) == 3
    assert {r.headers["x-api-key"] for r in seen} == {"secret"} and "secret" not in str(seen[0].url)
    assert accounts(scout, c) == 0 and len(seen) == 3  # nothing is asked twice within 30 days


def test_the_budget_of_the_month_holds_over_several_runs(folder):
    c, seen = client(lambda r: httpx.Response(200, json=answer(r.url.params["name"])))
    accounts(Scout("AAA", "BBB", "CCC"), c, budget=2)
    accounts(Scout("AAA", "BBB", "CCC"), c, budget=2)
    assert len(seen) == 2


@pytest.mark.parametrize(("status", "reason"), [(401, "key"), (429, "limit"), (500, "500"), (302, "302")])
def test_a_problem_of_the_service_stops_the_run_and_keeps_what_is_there(folder, status, reason, caplog):
    replies = iter([httpx.Response(200, json=answer("AAA"))])
    c, seen = client(
        lambda _: next(
            replies, httpx.Response(status, text="x", headers={"location": "https://other.example/"})
        )
    )
    scout = Scout("AAA", "BBB", "CCC")
    assert accounts(scout, c) == 1 and scout.sent["/accounts"][0]["symbol"] == "AAA"
    assert len(seen) == (4 if status == 429 else 2) and all(r.url.host == "stock.indianapi.in" for r in seen)


def test_answers_in_another_form_do_not_eat_the_budget(folder):
    c, seen = client(
        lambda r: httpx.Response(200, json={"companyProfile": {"exchangeCodeNse": r.url.params["name"]}})
    )
    (folder / "universe.csv").write_text("Symbol\n" + "\n".join(f"S{i}" for i in range(20)))
    assert accounts(Scout(*[f"S{i}" for i in range(20)]), c) == 1 and len(seen) == 3


FEED = b"""<?xml version="1.0"?><rss version="2.0"><channel><item><title>A</title>
<link>https://nsearchives.nseindia.in/corporate/a.pdf</link><description>AAA has informed the Exchange |SUBJECT: x</description>
<pubDate>03-Jan-2027 20:12:27</pubDate></item></channel></rss>"""


def test_announcements_are_asked_once_an_hour(folder):
    class Named(Scout):
        def call(self, method, path, body=None):
            return (
                [{"symbol": "AAA", "name": "Alpha"}] if method == "GET" else super().call(method, path, body)
            )

    scout = Named()
    c, seen = client(lambda _: httpx.Response(200, content=FEED.replace(b">A<", b">Alpha Limited<")))
    assert downloads.news(scout, c) == 0 and scout.sent["/news"][0]["symbol"] == "AAA"
    assert (folder / "dl" / "Online_announcements.xml").exists()
    assert downloads.news(scout, c) == 0 and len(seen) == 1
    assert seen[0].headers["user-agent"].startswith("stock-scout")


def test_a_refusal_is_said_and_not_worked_around(folder):
    c, seen = client(lambda _: httpx.Response(403))
    with pytest.raises(downloads.DownloadProblem, match="403"):
        downloads.news(Scout(), c)
    assert len(seen) == 1
    c, _ = client(lambda _: httpx.Response(200, content=b"<html>please enable cookies"))
    with pytest.raises(downloads.DownloadProblem, match="browser"):
        downloads.news(Scout(), c)


def test_the_newest_list_of_sizes_is_used(folder):
    content = amfi(folder / "source.xlsx").read_bytes()
    c, seen = client(
        lambda r: httpx.Response(200, content=content) if "30Jun2026" in r.url.path else httpx.Response(404)
    )
    (folder / "universe.csv").write_text("Industry,Symbol\nPower,S1\nPower,S300\n")
    scout = Scout("S1", "S300")
    assert downloads.sizes(scout, c, TODAY) == 0
    assert [x["size"] for x in scout.sent["/classes"]] == ["Large", "Small"]
    assert ["31Dec2026" in r.url.path for r in seen] == [True, True, False]
    downloads.sizes(scout, c, TODAY)
    assert len(seen) == 3  # December is asked again tomorrow, June never


def test_an_interrupted_file_is_not_left_behind(folder):
    memory = fundamentals.Memory(folder / "dl" / "accounts.json")
    memory.count(TODAY)
    assert json.loads((folder / "dl" / "accounts.json").read_text())["requests"] == {"2027-01": 1}
    (folder / "dl" / "accounts.json").write_text("{broken")
    assert fundamentals.Memory(folder / "dl" / "accounts.json").used(TODAY) == 0


def test_with_more_stocks_than_requests_each_month_adds_new_ones(folder):
    """Six stocks, two requests a month: the largest first, and nobody twice before all had their turn."""
    downloads.classes.write_sizes({f"S{i}": "Large" for i in range(6)}, downloads.classes.SIZES)
    (folder / "universe.csv").write_text("Symbol\nS5\n")
    scout = Scout(*[f"S{i}" for i in range(6)])
    c, seen = client(lambda r: httpx.Response(200, json=answer(r.url.params["name"])))
    for month in (1, 2, 3):
        downloads.accounts(
            scout, c, "k", date(2027, month, 4), older_than=None, budget=2, sleep=lambda _: None
        )
    assert [r.url.params["name"] for r in seen] == ["S5", "S0", "S1", "S2", "S3", "S4"]
    assert len(scout.sent["/accounts"]) == 6  # what was known before is still in the file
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
.venv/bin/python -m pytest -q tests/unit/test_collector.py tests/unit/test_live.py tests/unit/test_accounts.py tests/unit/test_news.py tests/unit/test_classes.py tests/unit/test_downloads.py tests/contract/test_kite_cli.py
```

Expected: `78 passed`. No login is needed. If some are `skipped`, `kite` is not installed or not found.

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

### Real data on the page, before Docker

The scripts in `scripts/*.sh` need the system of step 14. Until then, `scripts/alone.py` starts the same programs. Let market data, screener, orders and gateway run, each in its own terminal, then:

```bash
kite auth login
.venv/bin/python scripts/alone.py sync                      # real prices, holdings and sectors of the example list
.venv/bin/python scripts/alone.py download sizes            # large, mid, small caps
.venv/bin/python scripts/alone.py download news             # NSE's announcements
export INDIANAPI_KEY=…                                      # your free key from https://indianapi.in
.venv/bin/python scripts/alone.py download accounts --show INFY
.venv/bin/python scripts/alone.py download accounts
.venv/bin/python scripts/alone.py import trades ~/Downloads/tradebook-*.csv
```

The real stocks take the place of the invented ones. Wait a minute, because the screener keeps its copy for that long, then reload the page. The throwaway database forgets everything when it stops; `scripts/alone.py load` brings the invented stocks back.

## If it fails

| You see | Do this |
|---|---|
| The columns Sector and Size show “–” | `scripts/alone.py call screener GET /v1/classes` shows what is known. No sectors: the column `Industry` is missing in `data/universe.csv`, or `sync` was not run. No sizes: run `download sizes` |
| `Stock Scout does not answer` | The gateway is not running |
| `Run kite auth login` | The session ends at about 06:00 every day. Sign in again |
| `kite is not installed or not on PATH` | `docs/02-install-tools.md`, section 3 |

## Done

```bash
git add . && git commit -m "Step 12: collector"
```
