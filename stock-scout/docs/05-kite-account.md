# 05 Connect your Kite account

## 1. Sign in

Only you can do this step, in your own terminal:

```bash
kite auth login
kite doctor
```

`kite` asks for your user ID, password and second factor. It stores the user ID and a session token in `~/.config/kite/config.json`, readable by you only. It does not store your password.

The session ends at about 06:00 the next morning, so you sign in again on each day that you want new data. The login cannot be automated, and you should not try: a stored password plus a stored second factor is an open door to your account.

Try a few read commands:

```bash
kite portfolio holdings
kite market resolve NSE:INFY
kite --json historical candles --instrument-token 408065 --interval day \
  --from "2026-12-01 00:00:00" --to "2026-12-24 23:59:59" | jq '.candles[-1]'
```

## 2. The wrapper that can only read

`kite` can also place orders. The collector starts it through this wrapper, which knows five commands, all of them reading. The order desk builds on the same class and has its own, longer list (guide 16).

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


Kite allows three historical requests a second. The wrapper stays at 2.5.

## 3. Demo data

Invented stocks let you develop at any time, without a login and without touching your account.

**`scout_sdk/sample.py`**

```python
"""Invented stocks for development and tests. None of them exists, and the prices mean nothing."""

from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd

Candle = tuple[str, float, float, float, float, int]
DemoStock = tuple[str, str, int, list[Candle]]


def demo_candles(seed: int, end: date, sessions: int = 1600) -> list[Candle]:
    """A random walk whose drift and volatility change every few months, so all strategies find something."""
    rng = np.random.default_rng(seed)
    days = pd.bdate_range(end=end, periods=sessions)
    regimes = int(np.ceil(sessions / 90))
    drift = np.repeat(rng.normal(0.0004, 0.0016, regimes), 90)[:sessions]
    vol = np.repeat(rng.uniform(0.008, 0.026, regimes), 90)[:sessions]
    close = rng.uniform(80, 3000) * np.exp(np.cumsum(drift + vol * rng.standard_normal(sessions)))
    open_ = np.r_[close[0], close[:-1]] * np.exp(rng.normal(0, 0.003, sessions))
    high = np.maximum(open_, close) * (1 + rng.exponential(0.006, sessions))
    low = np.minimum(open_, close) * (1 - rng.exponential(0.006, sessions))
    volume = rng.lognormal(13.5, 0.5, sessions) * (1 + 40 * np.abs(close / open_ - 1))
    return [
        (f"{d:%Y-%m-%d}", round(o, 2), round(h, 2), round(lo, 2), round(c, 2), int(v))
        for d, o, h, lo, c, v in zip(days, open_, high, low, close, volume, strict=True)
    ]


def demo_universe(end: date, count: int = 60, sessions: int = 1600) -> list[DemoStock]:
    return [
        (
            f"DEMO{i:02d}",
            f"Demo Company {i:02d} (invented)",
            900_000 + i,
            demo_candles(1000 + i, end, sessions),
        )
        for i in range(1, count + 1)
    ]


def demo_minutes(candles: list[Candle], days: int = 5) -> list[Candle]:
    """Steps of five minutes for the last days, which begin and end like the candles of those days."""
    bars: list[Candle] = []
    for day, o, h, lo, c, v in candles[-days:]:
        rng = np.random.default_rng(int(o * 100))
        steps = rng.standard_normal(75).cumsum()
        steps -= np.linspace(0, steps[-1], 75)  # back to zero at the end, so the day closes where it should
        path = np.linspace(o, c, 76)
        path[1:] = np.clip(path[1:] + steps / (np.abs(steps).max() or 1) * (h - lo) * 0.45, lo, h)
        starts = pd.date_range(f"{day} 09:15", periods=75, freq="5min", tz="Asia/Kolkata")
        share = rng.dirichlet(np.linspace(2, 1, 75)) * v
        for i, at in enumerate(starts):
            a, b = float(path[i]), float(path[i + 1])
            top, low = min(h, max(a, b) * 1.0005), max(lo, min(a, b) * 0.9995)
            bars.append(
                (at.isoformat(), round(a, 2), round(top, 2), round(low, 2), round(b, 2), int(share[i]))
            )
    return bars


def demo_holdings(universe: list[DemoStock]) -> list[dict[str, Any]]:
    return [
        {
            "symbol": s,
            "quantity": 10 * (i + 1),
            "average_price": round(c[-1][4] * 0.9, 2),
            "last_price": c[-1][4],
        }
        for i, (s, _, _, c) in enumerate(universe[:4])
    ]


DEMO_SECTORS = (
    "Financial Services",
    "Information Technology",
    "Healthcare",
    "Power",
    "Consumer Durables",
    "Chemicals",
)


def demo_classes(universe: list[DemoStock]) -> list[dict[str, str]]:
    """Invented sectors and sizes: the first third is large, the next mid, the rest small."""
    third = max(1, len(universe) // 3)
    return [
        {"symbol": s, "sector": DEMO_SECTORS[i % 6], "size": ("Large", "Mid", "Small")[min(i // third, 2)]}
        for i, (s, _, _, _) in enumerate(universe)
    ]


def demo_trades(universe: list[DemoStock]) -> list[dict[str, Any]]:
    """Purchases behind the invented holdings, one of each kind: held for more than a year; long-term in
    about a month; half and half. The fourth holding has none, as if a file were missing."""
    out = []
    for h, ages in zip(demo_holdings(universe), ((500,), (335,), (500, 100), ()), strict=False):
        end = date.fromisoformat(next(c for s, _, _, c in universe if s == h["symbol"])[-1][0])
        out += [
            {
                "trade_id": f"{h['symbol']}-{n}", "symbol": h["symbol"], "day": f"{end - timedelta(days=age)}",
                "side": "buy", "quantity": h["quantity"] / len(ages), "price": h["average_price"],
            }
            for n, age in enumerate(ages)
        ]  # fmt: skip
    return out


def candle_frame(rows: list[Candle]) -> pd.DataFrame:
    """Candles in the form that field scripts receive."""
    frame = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])
    frame.index = pd.DatetimeIndex(pd.to_datetime(frame.pop("date")))
    return frame
```


The same stocks serve to try out new plug-ins.

## 4. The sync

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


What happens for each stock:

| Situation | Action |
|---|---|
| Never loaded | Load the full history, in steps of 1,999 days |
| Loaded before | Load the last ten days and add them |
| Past prices changed | Load the full history again |
| Up to date | Nothing |

Before 16:00 the sync stops at yesterday, because today's candle is still moving. If it is interrupted, run it again: it continues with the stocks that are missing.

## 5. Choose your stocks

**All companies on NSE are loaded.** The system takes every company that stands both in Kite's list and in AMFI's list of Indian companies. Kite alone names thousands of funds and bonds as well, and the strategies are not made for those. That leaves roughly 2,400 stocks.

| `STOCKS` in `.env` | What is loaded |
|---|---|
| `all`, or no such line | Every company on NSE, and your own list |
| `list` | Only the stocks in `data/universe.csv` |

What this leaves out: companies on the SME platform, shares that trade only in a special series such as BE, and companies listed after AMFI's latest list. The last ones have less than a year of prices anyway, and every strategy needs a year. Add a symbol to `data/universe.csv` if you miss one.

**What `data/universe.csv` is for.** Its stocks are loaded first, and its column `Industry` gives the sector. It starts with 27 large companies as an example:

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


**Sectors for more stocks.** AMFI's list has the size of every company but no sector. NSE Indices publishes sectors for the members of its indices. The widest one is NIFTY Total Market with about 750 companies:

1. Open <https://www.niftyindices.com> in your browser, find NIFTY Total Market under the broad market indices, and download its list of constituents. NSE Indices does not allow programs to do this.
2. Save it as `data/universe.csv`.

All other companies show “–” as sector. Under **Sector and size** you can choose "not known" for them. Refresh the file twice a year.

## 6. The first real sync

The system must be running (guide 11).

```bash
scripts/sync.sh
```

In a test with 26 stocks and 25 years of history each, the first sync took 64 seconds and a daily update about 15 seconds. All 2,400 stocks need far longer, because Kite allows only about 2.5 requests a second:

| | Requests | Time |
|---|---|---|
| First load of all stocks | One for each 5½ years of each stock, and one for the five-minute prices | One to two hours, once |
| Each day | Two for each stock | About half an hour |

The largest companies come first, so you can work with those after some minutes. An interrupted load continues where it stopped.

A real sync replaces the demo stocks in all screens.

## Checkpoint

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


```bash
.venv/bin/python -m pytest -q tests/unit/test_collector.py tests/contract/test_kite_cli.py
```

The contract tests start the `kite` program that you installed, against an imitation of Kite's API. They need no login. Run them after each `kite upgrade`, since the program is new and still changing.
