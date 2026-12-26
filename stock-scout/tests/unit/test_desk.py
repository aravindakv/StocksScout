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
