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
