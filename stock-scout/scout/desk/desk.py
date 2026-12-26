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
