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
