"""The only code in this project that can place an order.

It knows three things: buy shares on NSE for delivery, sell shares that you hold, and set a
stop-loss for them. Always with a limit price, never intraday, never derivatives, never at any
price. Everything else that `kite` could do has no path through this file.
"""

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from typing import Any, ClassVar

from scout.collector.kite_cli import READ_COMMANDS, KiteCli, KiteError, LoginRequired
from scout.common.resilience import RateLimiter

SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9&\-]{0,29}")  # cannot start with a dash and pass as an option
TAG = re.compile(r"[a-zA-Z0-9]{8,20}")


class Unknown(KiteError):
    """The answer got lost. The order may or may not exist: look before doing anything else."""


@dataclass(frozen=True)
class Order:
    symbol: str
    quantity: int
    limit: Decimal
    tag: str  # our own mark, by which the order can be found again
    variety: str  # regular, or amo for the time when the exchange is closed
    side: str = "BUY"

    def __post_init__(self) -> None:
        ok = (
            SYMBOL.fullmatch(self.symbol) and TAG.fullmatch(self.tag) and self.variety in ("regular", "amo")
            and type(self.quantity) is int and self.quantity > 0 and self.limit > 0 and self.side in ("BUY", "SELL")
        )  # fmt: skip
        if not ok:
            raise ValueError("not a valid order")

    @property
    def value(self) -> Decimal:
        return self.limit * self.quantity


@dataclass(frozen=True)
class Stop:
    """A trigger that waits at Zerodha for up to a year. If the price falls to it, Zerodha sends a sell
    order with the limit price. Kite calls this a GTT, "good till triggered"."""

    symbol: str
    quantity: int
    trigger: Decimal
    limit: Decimal
    price_now: Decimal
    tag: str  # GTTs carry no mark. This one only names the entry in our journal

    def __post_init__(self) -> None:
        ok = (
            SYMBOL.fullmatch(self.symbol) and TAG.fullmatch(self.tag) and type(self.quantity) is int
            and self.quantity > 0 and 0 < self.limit < self.trigger < self.price_now
        )  # fmt: skip
        if not ok:
            raise ValueError(
                "not a valid stop-loss: the limit must be below the trigger, and that below the price"
            )

    @property
    def value(self) -> Decimal:
        return self.limit * self.quantity


@dataclass(frozen=True)
class Owned:
    sellable: int  # delivered to your account and not pledged; shares bought yesterday are not in it
    authorised: int  # released for sale at CDSL today


def variety_at(now: datetime) -> str | None:
    """Which kind of order Zerodha takes at this time (IST), or None. Kite has the last word, for
    example on public holidays, which are not known here."""
    t, weekday = now.time(), now.weekday() < 5
    if weekday and time(9, 15) <= t < time(15, 30):
        return "regular"
    if time(1, 0) <= t < time(5, 30):  # maintenance
        return None
    if not weekday or t >= time(16, 0) or t < time(8, 58):
        return "amo"
    return None


class TradingKite(KiteCli):
    allowed: ClassVar[set[tuple[str, ...]]] = READ_COMMANDS | {
        ("user", "margins"),
        ("market", "ltp"),
        ("market", "resolve"),
        ("margins", "charges"),
        ("orders", "list"),
        ("gtt", "list"),
    }

    def __init__(self, binary: str = "kite") -> None:
        super().__init__(binary, retries=1)
        self.pace = RateLimiter(2)  # far below Kite's 10 orders a second

    # ---------- reading ----------
    def last_prices(self, symbols: list[str]) -> dict[str, Decimal]:
        got = self._run(("market", "ltp"), *(f"NSE:{s}" for s in symbols))
        return {k.removeprefix("NSE:"): Decimal(str(v["last_price"])) for k, v in got.items()}

    def tick_size(self, symbol: str) -> Decimal | None:
        """From Kite's own list, or None if the symbol is not an NSE share."""
        try:
            got = self._run(("market", "resolve"), f"NSE:{symbol}", timeout=300)
        except KiteError:
            return None
        found = [
            m
            for m in got.get("matches", [])
            if m.get("tradingsymbol") == symbol and m.get("exchange") == "NSE"
        ]
        return Decimal(str(found[0]["tick_size"])) if found and found[0].get("tick_size") else None

    def cash(self) -> Decimal:
        got = self._run(("user", "margins"), "--segment", "equity")
        got = got.get("equity", got)
        return Decimal(str(got["available"]["live_balance"]))

    def owned(self) -> dict[str, Owned]:
        """What can be sold today. Counted carefully: shares that are not delivered yet are left out."""
        found = {}
        for h in self._run(("portfolio", "holdings")):
            if h.get("product", "CNC") == "CNC":
                delivered = min(
                    int(h.get("quantity", 0)), int(h.get("realised_quantity", h.get("quantity", 0)))
                )
                found[h["tradingsymbol"]] = Owned(max(0, delivered), int(h.get("authorised_quantity") or 0))
        return found

    def charges(self, orders: list[Order]) -> Decimal:
        """Taxes and fees as Kite calculates them. This is a calculator: it places nothing."""
        body = [
            {"order_id": o.tag, "exchange": "NSE", "tradingsymbol": o.symbol, "transaction_type": o.side,
             "variety": "regular", "product": "CNC", "order_type": "LIMIT", "quantity": o.quantity,
             "average_price": float(o.limit)}
            for o in orders
        ]  # fmt: skip
        got = self._run(("margins", "charges"), "--input-json", json.dumps(body))
        return sum((Decimal(str(x["charges"]["total"])) for x in got), Decimal(0))

    def orders_by_tag(self) -> dict[str, dict[str, Any]]:
        return {o["tag"]: o for o in self._run(("orders", "list")) if o.get("tag")}

    def triggers(self) -> list[dict[str, Any]]:
        """All triggers on the account that sell a share, also those that you set in Kite yourself."""
        return [
            {
                "id": str(g["id"]), "symbol": g["condition"]["tradingsymbol"], "status": g["status"],
                "trigger": min(Decimal(str(v)) for v in g["condition"]["trigger_values"]),
                "quantity": int(g["orders"][0]["quantity"]),
                "problem": next((r["order_result"].get("rejection_reason") or "" for o in g["orders"]
                                 if (r := o.get("result")) and r.get("order_result")), ""),
            }
            for g in self._run(("gtt", "list"))
            if g["condition"]["exchange"] == "NSE" and any(o["transaction_type"] == "SELL" for o in g["orders"])
        ]  # fmt: skip

    # ---------- writing ----------
    def place(self, o: Order, *, live: bool) -> str | None:
        """Sends one order and returns its ID. Without `live`, kite only checks and prints the request."""
        got = self._write([
            "orders", "place", "--variety", o.variety, "--exchange", "NSE",
            "--tradingsymbol", o.symbol, "--transaction-type", o.side, "--order-type", "LIMIT",
            "--product", "CNC", "--validity", "DAY", "--quantity", str(o.quantity), "--price", format(o.limit, "f"),
            "--tag", o.tag,
        ], "order_id", live=live)  # fmt: skip
        return got

    def place_stop(self, s: Stop, *, live: bool) -> str | None:
        """Sets one stop-loss and returns the ID of the trigger."""
        condition = {"exchange": "NSE", "tradingsymbol": s.symbol, "trigger_values": [float(s.trigger)],
                     "last_price": float(s.price_now)}  # fmt: skip
        order = {"exchange": "NSE", "tradingsymbol": s.symbol, "transaction_type": "SELL", "quantity": s.quantity,
                 "order_type": "LIMIT", "product": "CNC", "price": float(s.limit)}  # fmt: skip
        return self._write([
            "gtt", "place", "--type", "single",
            "--condition-json", json.dumps(condition), "--orders-json", json.dumps([order]),
        ], "trigger_id", live=live)  # fmt: skip

    def _write(self, command: list[str], id_field: str, *, live: bool) -> str | None:
        """Never retried: after a lost answer, a second attempt could buy or sell twice."""
        argv = [self.binary, "--json", *command, "--confirm" if live else "--dry-run"]
        self.pace.wait()
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)  # noqa: S603
        except subprocess.TimeoutExpired:
            raise Unknown("Kite did not answer in time") from None
        try:
            got = json.loads(done.stdout)
        except json.JSONDecodeError:
            raise (Unknown if done.returncode != 2 else KiteError)(
                f"unexpected answer: {done.stderr[:200]}"
            ) from None
        if done.returncode == 0:
            if not live:
                if got.get("dry_run") is not True:
                    raise Unknown("kite did not confirm that this was a dry run")
                return None
            if isinstance(got, dict) and got.get(id_field):
                return str(got[id_field])
            raise Unknown("Kite accepted the request but returned no number")
        error = got.get("error", {})
        kind, message = error.get("type", "Error"), error.get("message", "rejected")
        if kind == "MissingSession" or "auth login" in message or "TokenException" in message:
            raise LoginRequired("sign in with `kite auth login`")
        # Only an explicit answer from Kite proves that there is no order. Anything else is unknown.
        answered = kind.endswith("Exception") or kind == "CloudflareBlocked"  # the latter never reached Kite
        if answered and kind not in ("NetworkException", "GeneralException", "DataException"):
            raise KiteError(message)
        raise Unknown(message)
