# Step 13: The order desk

**Goal:** the only program that can place an order, and only after you type a confirmation. In this step nothing reaches Zerodha.

**More about it:** `docs/16-orders.md`

## Create

This file is the only code that can order. It knows three things: buy for delivery, sell what you hold, and set a stop-loss.

**`scout/desk/kite_trade.py`**

```python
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
```


The journal writes each order down before it is sent, so that it is never sent twice:

**`scout/desk/journal.py`**

```python
"""What the desk has sent, in a small database file on your computer.

The entry is written BEFORE the order is sent, under a tag that depends only on plan and line. A
second attempt for the same line fails here, whatever happened in between: a double click, a crash,
or two desks.
"""

import hashlib
import pathlib
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal
from typing import Any

from scout.desk.kite_trade import Order, Stop


def tag_for(plan_id: str, line: int) -> str:
    return "ss" + hashlib.sha256(f"{plan_id}:{line}".encode()).hexdigest()[:16]


class AlreadySent(Exception):
    pass


class Journal:
    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._open()) as db, db:
            db.execute(
                """create table if not exists orders (
                     tag text primary key, plan_id text not null, line integer not null, day text not null,
                     symbol text not null, quantity integer not null, limit_price text not null,
                     state text not null, order_id text, message text not null default '',
                     kind text not null default 'buy', trigger_price text)"""
            )

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("pragma synchronous = full")  # on disk before we go on
        return db

    def begin(
        self, plan_id: str, line: int, o: Order | Stop, day: date, day_limit: Decimal, kind: str = "buy"
    ) -> None:
        """Notes the intention. Checks the day's total in the same step, so two desks cannot both pass.
        A stop-loss has no daily limit: it only acts if the price falls."""
        with closing(self._open()) as db:
            db.isolation_level = None
            db.execute("begin immediate")
            try:
                if kind != "stop" and self._total(db, day, kind) + o.value > day_limit:
                    raise ValueError(f"the limit of ₹{day_limit:,} a day would be exceeded")
                trigger = str(o.trigger) if isinstance(o, Stop) else None
                db.execute(
                    "insert into orders (tag, plan_id, line, day, symbol, quantity, limit_price, state, kind, "
                    "trigger_price) values (?, ?, ?, ?, ?, ?, ?, 'sending', ?, ?)",
                    (
                        o.tag,
                        plan_id,
                        line,
                        day.isoformat(),
                        o.symbol,
                        o.quantity,
                        str(o.limit),
                        kind,
                        trigger,
                    ),
                )
                db.execute("commit")
            except sqlite3.IntegrityError:
                db.execute("rollback")
                raise AlreadySent(f"{o.symbol} was sent before") from None
            except BaseException:
                db.execute("rollback")
                raise

    def update(self, tag: str, state: str, order_id: str | None = None, message: str = "") -> None:
        with closing(self._open()) as db, db:
            db.execute(
                "update orders set state = ?, order_id = coalesce(?, order_id), message = ? where tag = ?",
                (state, order_id, message[:500], tag),
            )

    @staticmethod
    def _total(db: sqlite3.Connection, day: date, kind: str) -> Decimal:
        rows = db.execute(
            "select quantity, limit_price from orders where day = ? and kind = ? "
            "and state not in ('rejected', 'cancelled')",
            (day.isoformat(), kind),
        )
        return sum((Decimal(r["limit_price"]) * r["quantity"] for r in rows), Decimal(0))

    def total(self, day: date, kind: str = "buy") -> Decimal:
        """The value of everything bought or sold from here on that day."""
        with closing(self._open()) as db:
            return self._total(db, day, kind)

    def being_sold(self, day: date) -> dict[str, int]:
        """Shares in sales of the day that Kite may not have taken off the holdings yet."""
        with closing(self._open()) as db:
            rows = db.execute(
                "select symbol, sum(quantity) as n from orders where day = ? and kind = 'sell' "
                "and state in ('sending', 'submitted', 'unknown') group by symbol",
                (day.isoformat(),),
            )
            return {r["symbol"]: r["n"] for r in rows}

    def unfinished(self) -> list[dict[str, Any]]:
        with closing(self._open()) as db:
            rows = db.execute(
                "select * from orders where state in ('sending', 'submitted', 'unknown', 'active') order by rowid"
            )
            return [dict(r) for r in rows]

    def recent(self) -> list[dict[str, Any]]:
        with closing(self._open()) as db:
            return [dict(r) for r in db.execute("select * from orders order by rowid desc limit 50")]
```


Review, limits, confirmation:

**`scout/desk/desk.py`**

```python
"""Reviews a plan with live data, and places it after confirmation.

There are three kinds of plans: buy, sell what you hold, and stop-losses for what you hold.
"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import structlog

from scout.collector.kite_cli import KiteError, LoginRequired
from scout.common.resilience import CircuitOpenError
from scout.desk.journal import AlreadySent, Journal, tag_for
from scout.desk.kite_trade import Order, Owned, Stop, TradingKite, Unknown, variety_at

log = structlog.get_logger()
IST = ZoneInfo("Asia/Kolkata")
WORD = {"buy": "BUY", "sell": "SELL", "stop": "STOP"}
CDSL = "without DDPI, authorise the shares at CDSL (Kite, Holdings, Authorise) on that day, or the sale is rejected"
MAX_MOVE = Decimal("0.05")  # a price that moved by more than 5% since the plan needs a new plan


class Refused(Exception):
    """The desk will not place this. The message says why."""


@dataclass(frozen=True)
class Limits:
    order: Decimal
    day: Decimal
    sell_order: Decimal = Decimal(100_000)
    sell_day: Decimal = Decimal(200_000)

    def one(self, kind: str) -> Decimal:
        return self.order if kind == "buy" else self.sell_order

    def whole_day(self, kind: str) -> Decimal:
        return self.day if kind == "buy" else self.sell_day


@dataclass
class ReviewLine:
    line: int
    symbol: str
    name: str
    quantity: int
    last_close: Decimal
    limit: Decimal
    live: Decimal | None
    value: Decimal
    trigger: Decimal | None = None  # only for a stop-loss
    blocked: str = ""  # why this line cannot be placed
    warning: str = ""


@dataclass
class Review:
    plan_id: str
    kind: str
    live: bool
    variety: str | None
    cash: Decimal | None
    charges: Decimal | None
    lines: list[ReviewLine]
    blocked: str = ""
    spent_today: Decimal = Decimal(0)
    digest: str = field(default="")

    def seal(self) -> None:
        """A fingerprint of exactly what you see. If anything differs when you confirm, nothing is placed."""
        shown = [
            self.plan_id,
            self.kind,
            self.live,
            self.variety,
            *([x.line, x.symbol, x.quantity, str(x.limit), str(x.trigger)] for x in self.lines),
        ]
        self.digest = hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:24]


def phrase(orders: int, *, live: bool, kind: str = "buy") -> str:
    return f"{WORD[kind] if live else 'TEST'} {orders}"


class Gateway:
    """The desk's view of the system in Docker: read plans, reserve one, report what happened."""

    def __init__(self, url: str, key: str) -> None:
        self.http = httpx.Client(base_url=url, headers={"authorization": f"Bearer {key}"}, timeout=30)

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        try:
            r = self.http.request(method, f"/api/desk{path}", json=body)
        except httpx.HTTPError:
            raise Refused("Stock Scout does not answer. Is it running?") from None
        if r.status_code >= 400:
            raise Refused(
                str(r.json().get("detail", "refused"))
                if "json" in r.headers.get("content-type", "")
                else "refused"
            )
        return r.json()

    def plans(self) -> list[dict[str, Any]]:
        return self._call("GET", "/plans")

    def claim(self, plan_id: str) -> None:
        self._call("POST", f"/plans/{plan_id}/claim")

    def report(self, plan_id: str, line: int, state: str, order_id: str | None, message: str) -> None:
        try:
            self._call(
                "PUT",
                f"/plans/{plan_id}/lines/{line}",
                {"state": state, "order_id": order_id, "message": message[:500]},
            )
        except Refused as exc:  # the journal has it; the page in Docker is only a mirror
            log.warning("report_failed", plan=plan_id, line=line, error=str(exc))


class Desk:
    def __init__(
        self, kite: TradingKite, gateway: Gateway, journal: Journal, limits: Limits, *, live: bool, ddpi: bool = False,
        now: Callable[[], datetime] = lambda: datetime.now(IST),
    ) -> None:  # fmt: skip
        self.kite, self.gateway, self.journal = kite, gateway, journal
        self.limits, self.live, self.ddpi, self.now = limits, live, ddpi, now

    def plan(self, plan_id: str) -> dict[str, Any]:
        found = next((p for p in self.gateway.plans() if p["id"] == plan_id), None)
        if found is None:
            raise Refused("this plan is not waiting any more")
        return found

    def review(self, plan_id: str) -> Review:
        plan, now = self.plan(plan_id), self.now()
        kind = plan.get("kind", "buy")
        lines = []
        for x in plan["lines"]:
            limit, trigger = Decimal(x["limit_price"]).normalize(), x.get("trigger_price")
            lines.append(
                ReviewLine(x["line"], x["symbol"], x["name"], x["quantity"], Decimal(x["last_close"]), limit, None,
                           limit * x["quantity"], Decimal(trigger).normalize() if trigger else None)
            )  # fmt: skip
        r = Review(
            plan_id, kind, self.live, "gtt" if kind == "stop" else variety_at(now), None, None, lines,
            spent_today=self.journal.total(now.date(), kind),
        )  # fmt: skip
        if r.variety is None:
            r.blocked = "Zerodha takes no orders at this time. Try again during market hours or after 16:00."
        try:
            live = self.kite.last_prices([x.symbol for x in lines])
            if kind == "buy":
                r.cash = self.kite.cash()
                owned, triggers = {}, []
            else:
                owned, triggers = self.kite.owned(), self.kite.triggers()
        except (LoginRequired, CircuitOpenError):
            r.blocked = "Kite has no valid session. Run `kite auth login` in a terminal, then reload."
            r.seal()
            return r
        except KiteError as exc:
            r.blocked = f"Kite does not answer: {exc}"
            r.seal()
            return r
        for x in lines:
            x.live = live.get(x.symbol)
            self._check_price(x, kind)
            if kind != "buy" and not x.blocked:
                waiting = [t for t in triggers if t["symbol"] == x.symbol and t["status"] == "active"]
                self._check_holding(x, kind, owned.get(x.symbol, Owned(0, 0)), waiting)
        open_lines = [x for x in lines if not x.blocked]
        if open_lines and kind != "stop":
            try:
                r.charges = self.kite.charges(
                    [self._order(plan_id, x, r.variety or "regular", kind) for x in open_lines]
                )
            except KiteError:
                r.charges = None  # shown as "not available"; it does not decide anything
        r.seal()
        return r

    def _check_price(self, x: ReviewLine, kind: str) -> None:
        tick, limit = self.kite.tick_size(x.symbol), self.limits.one(kind)
        if tick is None or x.live is None:
            x.blocked = "not a share that Kite knows on NSE"
        elif x.limit % tick != 0 or (x.trigger or Decimal(0)) % tick != 0:
            x.blocked = f"the price is not a multiple of {tick.normalize():f}; make a new plan after a sync"
        elif abs(x.live / x.last_close - 1) > MAX_MOVE:
            x.blocked = "the price moved by more than 5% since the plan"
        elif x.value > limit:
            x.blocked = f"above your limit of ₹{limit:,} per order"
        elif kind == "stop" and (x.trigger is None or not x.limit < x.trigger < x.live * Decimal("0.995")):
            x.blocked = "the trigger is too close to the price now, or above it"
        elif kind == "buy" and x.live > x.limit:
            x.warning = "the price is above your limit, so the order will wait and may not be filled"
        elif kind == "sell" and x.live < x.limit:
            x.warning = "the price is below your limit, so the order will wait and may not be filled"

    def _check_holding(self, x: ReviewLine, kind: str, have: Owned, waiting: list[dict[str, Any]]) -> None:
        free = have.sellable - self.journal.being_sold(self.now().date()).get(x.symbol, 0)
        ids = ", ".join(t["id"] for t in waiting)
        warnings = [x.warning] if x.warning else []
        if x.quantity > free:
            x.blocked = f"only {max(0, free)} delivered shares can be sold; shares bought yesterday are not among them"
        elif kind == "stop" and waiting:
            x.blocked = (
                f"Kite already has a trigger that sells this share (number {ids}). Delete it there first"
            )
        elif kind == "sell" and waiting:
            warnings.append(
                f"a trigger for this share waits in Kite (number {ids}). Delete it after the sale"
            )
        if not self.ddpi and (kind == "stop" or have.authorised < x.quantity):
            warnings.append(CDSL)
        x.warning = "; ".join(warnings)

    @staticmethod
    def _order(plan_id: str, x: ReviewLine, variety: str, kind: str) -> Order:
        return Order(x.symbol, x.quantity, x.limit, tag_for(plan_id, x.line), variety, WORD[kind])

    @staticmethod
    def _stop(plan_id: str, x: ReviewLine) -> Stop:
        assert x.trigger is not None and x.live is not None
        return Stop(x.symbol, x.quantity, x.trigger, x.limit, x.live, tag_for(plan_id, x.line))

    def _build(self, plan_id: str, x: ReviewLine, r: Review) -> Order | Stop:
        return (
            self._stop(plan_id, x) if r.kind == "stop" else self._order(plan_id, x, r.variety or "", r.kind)
        )

    def _hand_over(self, o: Order | Stop, *, live: bool) -> str | None:
        return self.kite.place_stop(o, live=live) if isinstance(o, Stop) else self.kite.place(o, live=live)

    def place(self, plan_id: str, chosen: list[int], digest: str, typed: str) -> list[dict[str, Any]]:
        """Places the chosen lines. Everything is checked again, on fresh data, before the first order."""
        r = self.review(plan_id)
        if r.blocked:
            raise Refused(r.blocked)
        if r.digest != digest:
            raise Refused("something changed since you looked. Review the plan again")
        lines = [x for x in r.lines if x.line in set(chosen)]
        if not lines or len(lines) != len(set(chosen)):
            raise Refused("choose at least one order")
        if bad := [x.symbol for x in lines if x.blocked]:
            raise Refused(f"cannot be placed: {', '.join(bad)}")
        words = phrase(len(lines), live=self.live, kind=r.kind)
        if typed.strip().upper() != words:
            raise Refused(f"type {words} to confirm")
        total = sum((x.value for x in lines), Decimal(0))
        day_limit = self.limits.whole_day(r.kind)
        if r.kind != "stop" and r.spent_today + total > day_limit:
            raise Refused(f"above your limit of ₹{day_limit:,} a day (₹{r.spent_today:,.0f} used)")
        if r.cash is not None and total > r.cash:
            raise Refused(f"needs ₹{total:,.0f}, but only ₹{r.cash:,.0f} is available")
        assert r.variety
        if not self.live:
            return [self._practice(plan_id, x, r) for x in lines]
        self.gateway.claim(plan_id)  # from here on nobody else can use this plan
        for x in r.lines:
            if x not in lines:
                self.gateway.report(plan_id, x.line, "skipped", None, x.blocked or "not chosen")
        done: list[dict[str, Any]] = []
        stop = ""
        for x in lines:
            if stop:
                state, order_id, message = "skipped", None, stop
                self.gateway.report(plan_id, x.line, state, order_id, message)
            else:
                state, order_id, message = self._send(plan_id, x, r)
                if state == "unknown":  # do not pile orders onto a connection that loses answers
                    stop = "not sent, because the answer to an earlier order was lost"
                elif message.startswith("sign in"):
                    stop = "not sent, because the Kite session ended"
            done.append({"symbol": x.symbol, "state": state, "order_id": order_id, "message": message})
        return done

    def _practice(self, plan_id: str, x: ReviewLine, r: Review) -> dict[str, Any]:
        try:
            self._hand_over(self._build(plan_id, x, r), live=False)
            state, message = "tested", "Kite CLI accepts this order. Nothing was sent."
        except KiteError as exc:
            state, message = "rejected", str(exc)
        return {"symbol": x.symbol, "state": state, "order_id": None, "message": message}

    def _send(self, plan_id: str, x: ReviewLine, r: Review) -> tuple[str, str | None, str]:
        o = self._build(plan_id, x, r)
        order_id: str | None = None
        try:
            self.journal.begin(plan_id, x.line, o, self.now().date(), self.limits.whole_day(r.kind), r.kind)
        except (AlreadySent, ValueError) as exc:
            return "skipped", None, str(exc)
        try:
            order_id = self._hand_over(o, live=True)
            if r.kind == "stop":
                state, message = "active", f"Waits at Zerodha for a price of ₹{x.trigger} or less."
            else:
                state, message = "submitted", "Kite has the order. Refresh to see whether it was filled."
        except Unknown as exc:
            state, message = (
                "unknown",
                f"{exc}. Check in Kite whether the order exists. It is not sent again.",
            )
        except KiteError as exc:  # also LoginRequired
            state, message = "rejected", str(exc)
        self.journal.update(o.tag, state, order_id, message)
        self.gateway.report(plan_id, x.line, state, order_id, message)
        log.info(
            "order",
            kind=r.kind,
            symbol=o.symbol,
            quantity=o.quantity,
            limit=str(o.limit),
            state=state,
            order_id=order_id,
        )
        return state, order_id, message

    def refresh(self) -> list[dict[str, Any]]:
        """Finds our orders in Kite's order book by their tag, and our stop-losses among the triggers, and
        updates journal and page. This also settles orders whose answer was lost."""
        waiting = self.journal.unfinished()
        stops = [j for j in waiting if j["kind"] == "stop"]
        orders = [j for j in waiting if j["kind"] != "stop"]
        book = self.kite.orders_by_tag() if orders else {}
        triggers = self.kite.triggers() if stops else []
        today = self.now().date().isoformat()
        for j in waiting:
            found = self._find_stop(j, triggers) if j["kind"] == "stop" else self._find_order(j, book)
            if found is None and j["state"] in ("sending", "unknown") and j["day"] == today:
                found = "unknown", None, "Kite does not list it. Check in Kite before you try again"
            if found and found[0] != "gone":
                state, order_id, message = found
                self.journal.update(j["tag"], state, order_id, message)
                self.gateway.report(j["plan_id"], j["line"], state, order_id, message)
        return self.journal.recent()

    @staticmethod
    def _find_order(j: dict[str, Any], book: dict[str, dict[str, Any]]) -> tuple[str, str | None, str] | None:
        if (o := book.get(j["tag"])) is None:
            return None  # the order book holds only the current day
        state = {"COMPLETE": "filled", "REJECTED": "rejected", "CANCELLED": "cancelled"}
        message = o.get("status_message") or o["status"].lower()
        return state.get(o["status"], "submitted"), str(o["order_id"]), message

    @staticmethod
    def _find_stop(j: dict[str, Any], triggers: list[dict[str, Any]]) -> tuple[str, str | None, str] | None:
        """By its number, or if that was lost, by share, quantity and trigger price."""
        same = [
            t for t in triggers
            if (t["id"] == j["order_id"] if j["order_id"] else (t["symbol"], t["quantity"], t["trigger"])
                == (j["symbol"], j["quantity"], Decimal(j["trigger_price"])))
        ]  # fmt: skip
        if not same:
            return None
        t = max(same, key=lambda t: int(t["id"]))
        if t["status"] == "active":
            return (
                "active",
                t["id"],
                f"Waits at Zerodha for a price of ₹{t['trigger'].normalize():f} or less.",
            )
        if t["status"] == "triggered":
            told = t["problem"] or "Look in Kite whether the sale was filled"
            return "triggered", t["id"], f"The price reached the trigger. {told}"
        return "cancelled", t["id"], f"Kite reports: {t['status']}"
```


**`scout/desk/app.py`**

```python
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
```


**`scout/desk/static/index.html`**

```html
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Order desk</title>
<link rel="stylesheet" href="/desk.css">
<script src="/desk.js" defer></script>
</head>
<body>
<header><h1>Order desk</h1><p id="mode"></p><button id="refresh" class="quiet">Refresh</button></header>
<main>
  <p id="message" role="alert" hidden></p>
  <section id="plans"></section>
  <section id="review" hidden></section>
  <section id="journal"></section>
</main>
</body>
</html>
```


**`scout/desk/static/desk.js`**

```javascript
"use strict";
const $ = (s) => document.querySelector(s);
const token = location.hash.slice(1) || sessionStorage.getItem("desk") || "";
if (location.hash) { sessionStorage.setItem("desk", token); history.replaceState(null, "", "/"); }

function el(tag, props = {}, ...children) { // text is set as text, never as HTML
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c != null));
  return node;
}
const rupees = (v) => (v == null ? "–" : `₹${Number(v).toLocaleString("en-IN", { maximumFractionDigits: 2 })}`);
const say = (text) => { $("#message").textContent = text || ""; $("#message").hidden = !text; };

async function api(method, path, body) {
  const r = await fetch(`/api${path}`, { method, headers: { "content-type": "application/json", "x-desk-token": token },
    body: body && JSON.stringify(body) });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : "The desk refused the request.");
  return data;
}
async function busy(button, work) {
  button.disabled = true; say("");
  try { await work(); } catch (e) { say(e.message); } finally { button.disabled = false; }
}
const KIND = {
  buy: { name: "Buy", text: "Buy for delivery on NSE, limit price, valid for one day.", most: "At most" },
  sell: { name: "Sell", text: "Sell shares that you hold, limit price, valid for one day.", most: "At least" },
  stop: { name: "Stop-loss", text: "Each stop-loss waits at Zerodha for up to a year. If the price falls to the trigger, Zerodha sends one sell order with the limit price. If the price jumps below the limit, that order may stay unfilled.", most: "Limit × shares" },
};
const table = (heads, rows) => el("div", { className: "scroll" }, el("table", {},
  el("thead", {}, el("tr", {}, ...heads.map((h) => el("th", { textContent: h })))), el("tbody", {}, ...rows)));

async function load() {
  const { live, plans, limits } = await api("GET", "/plans");
  document.body.classList.toggle("live", live);
  $("#mode").textContent = live ? "LIVE: orders you confirm are real" : "Practice mode: nothing is sent to the exchange";
  $("#plans").replaceChildren(el("h2", { textContent: "Waiting plans" }),
    plans.length ? table(["Created", "Kind", "Prices of", "Orders", "Value", ""], plans.map((p) => el("tr", {},
      el("td", { textContent: new Date(p.created_at).toLocaleString("en-IN") }), el("td", { textContent: KIND[p.kind].name }), el("td", { textContent: p.as_of }),
      el("td", { textContent: p.lines.map((l) => `${l.quantity} ${l.symbol}`).join(", ") }), el("td", { textContent: rupees(p.total) }),
      el("td", {}, el("button", { className: "quiet", textContent: "Review", onclick: (e) => busy(e.target, () => review(p.id)) })))))
      : el("p", { className: "soft", textContent: "No plan is waiting. Prepare one in Stock Scout: tick stocks in a result to buy, or open Holdings to sell or to set a stop-loss." }),
    el("p", { className: "soft", textContent: `Your limits: buy ${rupees(limits.order)} per order and ${rupees(limits.day)} a day; sell ${rupees(limits.sell_order)} per order and ${rupees(limits.sell_day)} a day.` }));
}

/** Closes the review. Nothing was sent, or it is already in the list of orders below. */
const back = () => el("button", { type: "button", className: "quiet back", textContent: "← Back to the plans",
  onclick: () => { $("#review").hidden = true; $("#review").replaceChildren(); say(""); scrollTo(0, 0); } });

async function review(id) {
  const r = await api("GET", `/plans/${id}`);
  const boxes = [], kind = KIND[r.kind], stop = r.kind === "stop";
  const rows = r.lines.map((x) => {
    const box = el("input", { type: "checkbox", checked: !x.blocked, disabled: Boolean(x.blocked || r.blocked), ariaLabel: `${kind.name} ${x.symbol}` });
    boxes.push([box, x]);
    return el("tr", {}, el("td", {}, box), el("td", { textContent: x.symbol, title: x.name }), el("td", { textContent: x.quantity }),
      ...(stop ? [el("td", { textContent: rupees(x.trigger) })] : []), el("td", { textContent: rupees(x.limit) }), el("td", { textContent: rupees(x.live) }), el("td", { textContent: rupees(x.value) }),
      el("td", { className: x.blocked ? "bad" : "warn", textContent: x.blocked || x.warning }));
  });
  const chosen = () => boxes.filter(([b]) => b.checked).map(([, x]) => x);
  const summary = el("p"), typed = el("input", { autocomplete: "off", ariaLabel: "Confirmation" }), hint = el("label");
  const go = el("button", { textContent: r.live ? "Place orders" : "Test orders" });
  const word = () => `${r.phrase} ${chosen().length}`;
  const update = () => {
    const total = chosen().reduce((s, x) => s + Number(x.value), 0);
    const fees = `Taxes and fees for the whole plan: about ${rupees(r.charges)}.`;
    summary.textContent = {
      buy: `${chosen().length} orders, at most ${rupees(total)}. Available: ${rupees(r.cash)}. ${fees} Bought today: ${rupees(r.spent_today)}.`,
      sell: `${chosen().length} orders, at least ${rupees(total)} if filled. ${fees} Sold today: ${rupees(r.spent_today)}.`,
      stop: `${chosen().length} stop-loss${chosen().length === 1 ? ". It costs nothing until it sells." : "es. They cost nothing until they sell."}`,
    }[r.kind];
    hint.textContent = `Type ${word()} to confirm`;
    go.disabled = Boolean(r.blocked) || !chosen().length || typed.value.trim().toUpperCase() !== word();
  };
  boxes.forEach(([b]) => (b.onchange = update));
  typed.oninput = update;
  hint.append(" ");
  go.onclick = () => busy(go, async () => {
    typed.disabled = true;
    const done = await api("POST", `/plans/${id}/place`, { lines: chosen().map((x) => x.line), digest: r.digest, typed: typed.value });
    $("#review").replaceChildren(back(), el("h2", { textContent: r.live ? "Sent" : "Test result" }),
      table(["Stock", "State", "Order number", ""], done.map((d) => el("tr", {}, ...[d.symbol, d.state, d.order_id ?? "–", d.message].map((t) => el("td", { textContent: t }))))));
    await load(); if (r.live) await journal();
  });
  const time = r.variety === "amo" ? "After-market orders: they go to the exchange at the next opening." : r.variety === "regular" ? "Orders go to the exchange at once." : "";
  $("#review").replaceChildren(back(), el("h2", { textContent: `Review: ${kind.name}` }),
    r.blocked ? el("p", { className: "bad", textContent: r.blocked }) : el("p", { textContent: `${kind.text} ${time}` }),
    table(["", "Stock", "Shares", ...(stop ? ["Trigger"] : []), "Limit", "Price now", kind.most, "Note"], rows), summary, el("div", { id: "confirm" }, hint, typed, go));
  $("#review").hidden = false;
  update();
}

async function journal() {
  const rows = await api("POST", "/refresh");
  $("#journal").replaceChildren(el("h2", { textContent: "Orders sent from here" }),
    rows.length ? table(["Day", "Kind", "Stock", "Shares", "Limit", "State", "Order number", ""], rows.map((o) => el("tr", {},
      ...[o.day, KIND[o.kind].name, o.symbol, o.quantity, rupees(o.limit_price), o.state, o.order_id ?? "–", o.message].map((t) => el("td", { textContent: t })))))
      : el("p", { className: "soft", textContent: "None yet." }));
}
$("#refresh").onclick = (e) => busy(e.target, async () => { await load(); await journal(); });
(async () => { try { await load(); await journal(); } catch (e) { say(e.message); } })();
```


**`scout/desk/static/desk.css`**

```css
:root { --ink: #17211f; --soft: #55645f; --line: #d5ddd9; --ground: #f4f7f5; --panel: #fff; --accent: #0b6b57;
  --live: #a32020; --warn: #8a4b00; color-scheme: light dark; }
@media (prefers-color-scheme: dark) {
  :root { --ink: #e6edea; --soft: #9db0a9; --line: #33423d; --ground: #101715; --panel: #18211e; --accent: #5cc7ae;
    --live: #e06a6a; --warn: #e2a65a; }
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
body { margin: 0; background: var(--ground); color: var(--ink); font: 16px/1.5 system-ui, sans-serif; }
header { display: flex; align-items: baseline; gap: 1rem; padding: .9rem 1.5rem; border-bottom: 1px solid var(--line); }
h1 { font-size: 1.25rem; margin: 0; }
h2 { font-size: 1.05rem; margin: 1.6rem 0 .5rem; }
#mode { flex: 1; margin: 0; color: var(--soft); }
.live #mode { color: var(--live); font-weight: 700; }
main { max-width: 62rem; margin: 0 auto; padding: .5rem 1.5rem 3rem; }
button { font: inherit; font-weight: 600; padding: .5rem .95rem; border: 1px solid var(--accent); border-radius: 5px;
  background: var(--accent); color: var(--panel); cursor: pointer; }
button.quiet { background: none; color: var(--accent); border-color: var(--line); }
.live #confirm button { background: var(--live); border-color: var(--live); }
button:disabled { opacity: .5; cursor: default; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
input { font: inherit; color: var(--ink); background: var(--panel); border: 1px solid var(--line); border-radius: 5px; padding: .45rem .6rem; }
.scroll { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-variant-numeric: tabular-nums; }
th, td { padding: .45rem .8rem .45rem 0; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
th { font-size: .85rem; color: var(--soft); }
.n { text-align: right; }
.warn { color: var(--warn); }
.bad, #message { color: var(--live); }
.soft { color: var(--soft); }
#confirm { display: flex; flex-wrap: wrap; align-items: center; gap: .7rem; margin-top: 1rem; }
```


**`scripts/desk.sh`**

```bash
#!/usr/bin/env bash
# Opens the order desk. Sign in to Kite first: kite auth login
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv/bin/python -m scout.desk.app
```


```bash
chmod +x scripts/desk.sh
```

**`tests/unit/test_desk.py`**

```python
"""The order desk with a scripted Kite. No test in this file can reach a real account."""

import dataclasses
from datetime import datetime, timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from scout.collector.kite_cli import KiteError, LoginRequired
from scout.desk.app import create_desk
from scout.desk.desk import IST, Desk, Limits, Refused
from scout.desk.journal import AlreadySent, Journal, tag_for
from scout.desk.kite_trade import Order, Owned, Stop, TradingKite, Unknown, variety_at

PLAN = "11111111-1111-1111-1111-111111111111"
EVENING = datetime(2026, 12, 24, 18, 0, tzinfo=IST)


class Kite:
    def __init__(self):
        self.sent, self.answers, self.book = [], {}, {}
        self.live = {"AAA": D("100"), "BBB": D("50")}
        self.money, self.session = D(100_000), True
        self.shares = {"AAA": Owned(10, 10), "BBB": Owned(4, 0)}
        self.gtts = []

    def last_prices(self, symbols):
        if not self.session:
            raise LoginRequired("sign in")
        return {s: p for s, p in self.live.items() if s in symbols}

    def cash(self):
        return self.money

    def tick_size(self, symbol):
        return D("0.05") if symbol in self.live else None

    def charges(self, orders):
        return D("12.3")

    def orders_by_tag(self):
        return self.book

    def owned(self):
        return self.shares

    def triggers(self):
        return self.gtts

    def place_stop(self, stop, *, live):
        return self.place(stop, live=live)

    def place(self, order, *, live):
        self.sent.append((order, live))
        answer = self.answers.get(order.symbol, f"id-{order.symbol}")
        if isinstance(answer, Exception):
            raise answer
        return answer if live else None


class Gateway:
    def __init__(self):
        self.status, self.reports, self.kind = "waiting", [], "buy"
        self.lines = [self.line(1, "AAA", 10, "100", "100.50"), self.line(2, "BBB", 4, "50", "50.25")]

    @staticmethod
    def line(n, symbol, quantity, close, limit):
        return {
            "line": n,
            "symbol": symbol,
            "name": symbol,
            "quantity": quantity,
            "last_close": close,
            "limit_price": limit,
            "tick_size": "0.05",
        }

    def plans(self):
        return [{"id": PLAN, "kind": self.kind, "lines": self.lines}] if self.status == "waiting" else []

    def claim(self, plan_id):
        if self.status != "waiting":
            raise Refused("not waiting any more")
        self.status = "claimed"

    def report(self, plan_id, line, state, order_id, message):
        self.reports.append((line, state, order_id))


@pytest.fixture
def desk(tmp_path):
    return Desk(
        Kite(),
        Gateway(),
        Journal(tmp_path / "j.db"),
        Limits(D(25_000), D(100_000)),
        live=True,
        now=lambda: EVENING,
    )


def confirm(desk, lines=(1, 2), typed=None, digest=None):
    r = desk.review(PLAN)
    return desk.place(
        PLAN, list(lines), digest or r.digest, typed or f"{'BUY' if desk.live else 'TEST'} {len(lines)}"
    )


def test_confirmed_orders_are_sent_exactly_as_shown(desk):
    done = confirm(desk)
    assert [d["state"] for d in done] == ["submitted", "submitted"]
    a, b = (o for o, _ in desk.kite.sent)
    assert a == Order("AAA", 10, D("100.5"), tag_for(PLAN, 1), "amo") and b.symbol == "BBB"
    assert desk.gateway.reports == [(1, "submitted", "id-AAA"), (2, "submitted", "id-BBB")]
    assert desk.journal.total(EVENING.date()) == D("1206")


@pytest.mark.parametrize("typed", ["", "yes", "BUY", "BUY 1", "BUY 3", "TEST 2"])
def test_nothing_is_sent_without_the_exact_words(desk, typed):
    with pytest.raises(Refused, match="type BUY 2"):
        confirm(desk, typed=typed or " ")
    assert desk.kite.sent == [] and desk.gateway.status == "waiting"


def test_practice_mode_sends_nothing_and_keeps_the_plan(desk):
    desk.live = False
    done = confirm(desk)
    assert [d["state"] for d in done] == ["tested", "tested"]
    assert all(live is False for _, live in desk.kite.sent)
    assert desk.gateway.status == "waiting" and desk.journal.recent() == []


def test_a_plan_that_changed_after_the_review_is_refused(desk):
    seen = desk.review(PLAN).digest
    desk.gateway.lines[0]["quantity"] = 1000
    with pytest.raises(Refused, match="something changed"):
        confirm(desk, digest=seen)
    assert desk.kite.sent == []


def test_a_plan_can_be_used_only_once(desk):
    confirm(desk)
    with pytest.raises(Refused, match="not waiting"):
        confirm(desk)
    desk.gateway.status = "waiting"  # even if the system in Docker lost its memory
    done = confirm(desk)
    assert [d["state"] for d in done] == ["skipped", "skipped"] and len(desk.kite.sent) == 2


def test_only_the_chosen_lines_are_sent(desk):
    confirm(desk, lines=[2])
    assert [o.symbol for o, _ in desk.kite.sent] == ["BBB"]
    assert (1, "skipped", None) in desk.gateway.reports


def test_lost_answer_stops_the_rest_and_is_settled_by_the_tag(desk):
    desk.kite.answers["AAA"] = Unknown("Kite did not answer in time")
    done = confirm(desk)
    assert [d["state"] for d in done] == ["unknown", "skipped"] and len(desk.kite.sent) == 1
    desk.kite.book = {tag_for(PLAN, 1): {"order_id": 77, "status": "COMPLETE", "status_message": None}}
    assert desk.refresh()[0]["state"] == "filled" and desk.gateway.reports[-1] == (1, "filled", "77")
    assert len(desk.kite.sent) == 1  # never sent a second time


def test_lost_order_that_never_arrived_stays_unknown(desk):
    desk.kite.answers["AAA"] = Unknown("lost")
    confirm(desk, lines=[1])
    assert desk.refresh()[0]["state"] == "unknown"


def test_a_rejected_order_does_not_stop_the_others_and_frees_its_money(desk):
    desk.kite.answers["AAA"] = KiteError("Insufficient funds")
    assert [d["state"] for d in confirm(desk)] == ["rejected", "submitted"]
    assert desk.journal.total(EVENING.date()) == D("201")


@pytest.mark.parametrize(
    ("prepare", "reason"),
    [
        (lambda d: d.kite.live.update(AAA=D("106")), "AAA"),  # moved by 6%
        (lambda d: d.kite.live.pop("AAA"), "AAA"),  # unknown to Kite
        (lambda d: d.gateway.lines[0].update(limit_price="100.52"), "AAA"),  # not a valid price step
        (lambda d: d.gateway.lines[0].update(quantity=300), "AAA"),  # ₹30,150 is above the limit per order
        (lambda d: setattr(d.kite, "money", D(100)), "only ₹100"),
        (lambda d: setattr(d, "limits", Limits(D(25_000), D(1000))), "a day"),
        (lambda d: setattr(d.kite, "session", False), "kite auth login"),
        (lambda d: setattr(d, "now", lambda: EVENING.replace(hour=2)), "at this time"),
    ],
)  # fmt: skip
def test_reasons_to_refuse(desk, prepare, reason):
    prepare(desk)
    with pytest.raises(Refused, match=reason):
        confirm(desk)
    assert desk.kite.sent == []


def test_day_limit_counts_earlier_orders(desk):
    desk.limits = Limits(D(25_000), D(1300))
    confirm(desk)
    desk.gateway = Gateway()
    desk.gateway.lines = [Gateway.line(9, "BBB", 2, "50", "50.25")]
    with pytest.raises(Refused, match="₹1,206 used"):
        confirm(desk, lines=[9])


def test_journal_refuses_the_same_line_twice_even_after_a_crash(tmp_path):
    order = Order("AAA", 1, D(100), tag_for(PLAN, 1), "regular")
    Journal(tmp_path / "j.db").begin(PLAN, 1, order, EVENING.date(), D(1000))  # and the program dies here
    again = Journal(tmp_path / "j.db")
    with pytest.raises(AlreadySent):
        again.begin(PLAN, 1, order, EVENING.date(), D(1000))
    assert again.unfinished()[0]["state"] == "sending"


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        ("2026-12-24 09:14", None), ("2026-12-24 09:15", "regular"), ("2026-12-24 15:29", "regular"), ("2026-12-24 15:30", None),
        ("2026-12-24 15:59", None), ("2026-12-24 16:00", "amo"), ("2026-12-25 00:30", "amo"), ("2026-12-25 03:00", None),
        ("2026-12-25 08:57", "amo"), ("2026-12-25 08:58", None), ("2026-12-26 12:00", "amo"),
    ],
)  # fmt: skip
def test_order_kind_by_time(when, expected):
    assert variety_at(datetime.fromisoformat(when).replace(tzinfo=IST)) == expected


@pytest.mark.parametrize(
    "change",
    [
        {"symbol": "A B"},
        {"symbol": "a"},
        {"quantity": 0},
        {"quantity": -5},
        {"limit": D(0)},
        {"variety": "co"},
        {"tag": "a-b"},
    ],
)
def test_impossible_orders_cannot_even_be_built(change):
    good = Order("AAA", 1, D(1), "ss12345678", "amo")
    with pytest.raises(ValueError):
        dataclasses.replace(good, **change)


def test_the_trading_wrapper_still_refuses_other_commands():
    kite = TradingKite("/nonexistent")
    for command in [
        ("orders", "cancel"),
        ("gtt", "place"),
        ("request", "post"),
        ("portfolio", "convert"),
        ("orders", "place"),
    ]:
        with pytest.raises(PermissionError):
            kite._run(command)


# ---------- the page of the desk ----------
def client(desk, host="127.0.0.1:8090", token="t" * 43):
    return TestClient(
        create_desk(desk, "t" * 43, 8090), base_url=f"http://{host}", headers={"x-desk-token": token}
    )


def test_page_needs_the_token_and_the_right_address(desk):
    assert client(desk).get("/api/plans").status_code == 200
    assert client(desk, token="wrong").get("/api/plans").status_code == 401
    assert client(desk, token="").post(f"/api/plans/{PLAN}/place", json={}).status_code == 401
    assert client(desk, host="evil.example:8090").get("/api/plans").status_code == 421
    assert client(desk).get("/desk.py").status_code == 404


def test_review_and_confirmation_over_http(desk):
    c = client(desk)
    r = c.get(f"/api/plans/{PLAN}").json()
    assert r["phrase"] == "BUY" and r["variety"] == "amo" and D(r["lines"][0]["value"]) == D("1005")
    body = {"lines": [1, 2], "digest": r["digest"], "typed": "buy 2"}
    assert [d["state"] for d in c.post(f"/api/plans/{PLAN}/place", json=body).json()] == [
        "submitted",
        "submitted",
    ]
    assert c.post(f"/api/plans/{PLAN}/place", json=body).status_code == 409
    assert len(c.post("/api/refresh").json()) == 2


def test_overnight_orders_count_for_the_day_they_were_sent(desk):
    confirm(desk)
    assert desk.journal.total(EVENING.date() + timedelta(days=1)) == 0


# ---------- selling ----------
@pytest.fixture
def selling(desk):
    desk.gateway.kind = "sell"
    desk.gateway.lines = [
        desk.gateway.line(1, "AAA", 10, "100", "99.50"),
        desk.gateway.line(2, "BBB", 4, "50", "49.75"),
    ]
    return desk


def test_a_sale_is_sent_as_a_sale_and_counted_separately(selling):
    done = confirm(selling, typed="SELL 2")
    assert [d["state"] for d in done] == ["submitted", "submitted"]
    assert selling.kite.sent[0][0] == Order("AAA", 10, D("99.5"), tag_for(PLAN, 1), "amo", "SELL")
    day = EVENING.date()
    assert selling.journal.total(day, "sell") == D("1194") and selling.journal.total(day) == 0


@pytest.mark.parametrize("typed", ["BUY 2", "STOP 2", "SELL 1"])
def test_the_words_of_another_kind_do_not_confirm_a_sale(selling, typed):
    with pytest.raises(Refused, match="type SELL 2"):
        confirm(selling, typed=typed)
    assert selling.kite.sent == []


def test_more_than_you_hold_cannot_be_sold(selling):
    selling.kite.shares["AAA"] = Owned(9, 9)
    assert "only 9 delivered" in selling.review(PLAN).lines[0].blocked
    selling.kite.shares.pop("BBB")
    assert "only 0" in selling.review(PLAN).lines[1].blocked


def test_shares_in_an_open_sale_cannot_be_sold_again(selling):
    selling.kite.shares["AAA"] = Owned(15, 15)
    other = Order("AAA", 6, D(99), "ss00000000", "amo", "SELL")
    selling.journal.begin("other", 1, other, EVENING.date(), D(10_000), "sell")
    assert "only 9 delivered" in selling.review(PLAN).lines[0].blocked


def test_the_missing_authorisation_is_mentioned(selling):
    a, b = selling.review(PLAN).lines
    assert a.warning == "" and "CDSL" in b.warning  # AAA is authorised, BBB is not
    selling.ddpi = True
    assert selling.review(PLAN).lines[1].warning == ""


def test_sales_have_their_own_limits(selling):
    selling.limits = Limits(D(1), D(1), D(995), D(1000))
    assert not selling.review(PLAN).lines[0].blocked
    with pytest.raises(Refused, match="1,000 a day"):
        confirm(selling, typed="SELL 2")


# ---------- stop-loss ----------
@pytest.fixture
def stopping(desk):
    desk.gateway.kind = "stop"
    desk.gateway.lines = [desk.gateway.line(1, "AAA", 10, "100", "88.20") | {"trigger_price": "90"}]
    return desk


def test_a_stop_loss_is_set_and_followed(stopping):
    stopping.kite.answers["AAA"] = "77"
    (done,) = confirm(stopping, lines=(1,), typed="STOP 1")
    assert done["state"] == "active"
    assert stopping.kite.sent == [(Stop("AAA", 10, D("90"), D("88.2"), D(100), tag_for(PLAN, 1)), True)]
    gtt = {"id": "77", "symbol": "AAA", "quantity": 10, "trigger": D(90), "status": "triggered"}
    stopping.kite.gtts = [gtt | {"problem": "no holdings"}]
    (entry,) = stopping.refresh()
    assert entry["state"] == "triggered" and "no holdings" in entry["message"]
    assert stopping.refresh()[0]["state"] == "triggered"


def test_a_lost_stop_loss_is_found_by_share_quantity_and_trigger(stopping):
    stopping.kite.answers["AAA"] = Unknown("lost")
    (done,) = confirm(stopping, lines=(1,), typed="STOP 1")
    assert done["state"] == "unknown"
    base = {"symbol": "AAA", "quantity": 10, "trigger": D(90), "status": "active", "problem": ""}
    stopping.kite.gtts = [base | {"id": "5", "trigger": D(80)}, base | {"id": "6"}]
    (entry,) = stopping.refresh()
    assert (entry["state"], entry["order_id"]) == ("active", "6") and len(stopping.kite.sent) == 1


def test_a_second_stop_loss_for_a_share_is_refused(stopping):
    stopping.kite.gtts = [
        {"id": "9", "symbol": "AAA", "quantity": 10, "trigger": D(85), "status": "active", "problem": ""}
    ]
    assert "number 9" in stopping.review(PLAN).lines[0].blocked
    stopping.gateway.kind = "sell"
    assert "Delete it after the sale" in stopping.review(PLAN).lines[0].warning


@pytest.mark.parametrize("now", ["90", "89", "90.3"])
def test_a_trigger_must_lie_below_the_price(stopping, now):
    stopping.kite.live["AAA"] = D(now)
    stopping.gateway.lines[0]["last_close"] = now
    assert "too close" in stopping.review(PLAN).lines[0].blocked


def test_a_stop_loss_always_mentions_the_authorisation_without_ddpi(stopping):
    assert "CDSL" in stopping.review(PLAN).lines[0].warning


@pytest.mark.parametrize(
    "change",
    [{"trigger": D(101)}, {"limit": D(90)}, {"limit": D(95)}, {"quantity": 0}, {"symbol": "--confirm"}],
)
def test_impossible_stop_losses_cannot_be_built(change):
    good = Stop("AAA", 1, D(90), D(88), D(100), "ss00000000")
    with pytest.raises(ValueError):
        dataclasses.replace(good, **change)
```


**`tests/contract/test_kite_orders.py`**

```python
"""Does the installed `kite` send an order exactly as it was confirmed? The orders go to the imitation."""

import json
from decimal import Decimal

import pytest

from scout.collector.kite_cli import KiteError, LoginRequired
from scout.desk import kite_trade
from scout.desk.kite_trade import Order, Owned, Stop, TradingKite, Unknown
from tests.contract.imitation import BINARY, NEEDS_KITE, Api

pytestmark = NEEDS_KITE
BUY = Order("INFY", 3, Decimal("1080.5"), "ss0123456789abcdef", "regular")


@pytest.fixture
def trading(kite):
    return TradingKite(BINARY)


def test_dry_run_sends_nothing(trading):
    assert trading.place(BUY, live=False) is None
    assert Api.orders == [] and Api.seen == []


def test_live_order_reaches_kite_with_exactly_these_fields(trading):
    assert trading.place(BUY, live=True) == "151220000000000"
    assert Api.orders == [{
        "path": "/orders/regular", "exchange": "NSE", "tradingsymbol": "INFY", "transaction_type": "BUY", "order_type": "LIMIT",
        "quantity": "3", "product": "CNC", "price": "1080.5", "validity": "DAY", "tag": "ss0123456789abcdef",
    }]  # fmt: skip


def test_after_market_order_uses_its_own_address(trading):
    trading.place(Order("M&M", 1, Decimal(3000), "ss0123456789abcdef", "amo"), live=True)
    assert Api.orders[0]["path"] == "/orders/amo" and Api.orders[0]["tradingsymbol"] == "M&M"


def test_rejection_is_final_and_a_server_error_is_unknown(trading):
    Api.status, Api.error = 400, "InputException"
    with pytest.raises(KiteError) as exc:
        trading.place(BUY, live=True)
    assert not isinstance(exc.value, Unknown)
    Api.status, Api.error = 503, "NetworkException"
    with pytest.raises(Unknown):
        trading.place(BUY, live=True)
    assert len(Api.orders) == 2  # one request each: orders are never repeated


def test_timeout_is_unknown_and_not_repeated(trading, monkeypatch):
    real = kite_trade.subprocess.run
    monkeypatch.setattr(kite_trade.subprocess, "run", lambda *a, **kw: real(*a, **(kw | {"timeout": 1})))
    Api.hang = 2
    with pytest.raises(Unknown, match="in time"):
        trading.place(BUY, live=True)
    assert len(Api.orders) == 1


def test_no_session(trading, monkeypatch):
    monkeypatch.delenv("KITE_ACCESS_TOKEN")
    with pytest.raises(LoginRequired):
        trading.place(BUY, live=True)


def test_figures_for_the_review(trading, tmp_path):
    row = {"instrument_token": 408065, "tradingsymbol": "INFY", "name": "INFOSYS", "exchange": "NSE", "expiry": None,
           "strike": None, "tick_size": 0.1, "lot_size": 1, "instrument_type": "EQ", "segment": "NSE"}  # fmt: skip
    (tmp_path / "kite").mkdir()
    (tmp_path / "kite" / "instruments.json").write_text(json.dumps([row]))
    assert trading.last_prices(["INFY"]) == {"INFY": Decimal("1074.35")}
    assert trading.cash() == Decimal("99725.05")
    assert trading.tick_size("INFY") == Decimal("0.1") and trading.tick_size("DEMO01") is None
    assert trading.charges([BUY]) == Decimal("1.5")
    assert trading.orders_by_tag()["ss0123456789abcdef"]["status"] == "COMPLETE"


def test_a_sale_differs_only_in_its_direction(trading):
    trading.place(Order("INFY", 3, Decimal("1080.5"), "ss0123456789abcdef", "regular", "SELL"), live=True)
    assert Api.orders[0]["transaction_type"] == "SELL" and Api.orders[0]["order_type"] == "LIMIT"


STOP = Stop("INFY", 3, Decimal("970.5"), Decimal("951"), Decimal("1075"), "ss0123456789abcdef")


def test_a_stop_loss_reaches_kite_with_exactly_these_fields(trading):
    assert trading.place_stop(STOP, live=False) is None and Api.orders == []
    assert trading.place_stop(STOP, live=True) == "123"
    (sent,) = Api.orders
    assert sent["path"] == "/gtt/triggers" and sent["type"] == "single"
    assert json.loads(sent["condition"]) == {
        "exchange": "NSE", "tradingsymbol": "INFY", "trigger_values": [970.5], "last_price": 1075.0,
    }  # fmt: skip
    assert json.loads(sent["orders"]) == [{
        "exchange": "NSE", "tradingsymbol": "INFY", "transaction_type": "SELL", "quantity": 3, "order_type": "LIMIT",
        "product": "CNC", "price": 951.0,
    }]  # fmt: skip


def test_a_lost_stop_loss_is_unknown(trading):
    Api.status, Api.error = 503, "NetworkException"
    with pytest.raises(Unknown):
        trading.place_stop(STOP, live=True)
    assert len(Api.orders) == 1


def test_holdings_and_triggers_are_read_correctly(trading):
    assert trading.owned() == {"AARON": Owned(1, 1)}  # not the 1,000 shares bought with borrowed money
    assert trading.triggers() == [
        {
            "id": "105099",
            "symbol": "RAIN",
            "status": "triggered",
            "trigger": Decimal("93.7"),
            "quantity": 7,
            "problem": "Not authorised",
        }
    ]
```


## Test this step

```bash test
.venv/bin/python -m pytest -q tests/unit/test_desk.py tests/contract/test_kite_orders.py
```

Expected: `77 passed`. The second file places orders with your real `kite` program at the imitation on your computer, and compares every field.

Read these four tests; they are the reason why you can trust this part:

| Test | It proves |
|---|---|
| `test_nothing_is_sent_without_the_exact_words` | A stray click does nothing |
| `test_lost_answer_stops_the_rest_and_is_settled_by_the_tag` | A broken connection does not buy twice |
| `test_more_than_you_hold_cannot_be_sold` | You never sell shares that are not there |
| `test_a_plan_that_changed_after_the_review_is_refused` | You confirm what you saw, or nothing |

## Try it by hand

Look at an order without sending it. `--dry-run` only prints the request:

```bash
kite --json orders place --dry-run --variety regular --exchange NSE --tradingsymbol INFY \
  --transaction-type BUY --order-type LIMIT --product CNC --validity DAY --quantity 1 --price 1000
```

The answer contains `"dry_run": true`. A stop-loss looks like this:

```bash
kite --json gtt place --dry-run --type single \
  --condition-json '{"exchange":"NSE","tradingsymbol":"INFY","trigger_values":[900],"last_price":1000}' \
  --orders-json '[{"exchange":"NSE","tradingsymbol":"INFY","transaction_type":"SELL","quantity":1,"order_type":"LIMIT","product":"CNC","price":882}]'
```
 **Never add `--confirm` while you are trying things out.** With it, the order is real.

The desk itself needs the running system. You use it in step 16.

## Done

```bash
git add . && git commit -m "Step 13: order desk"
```
