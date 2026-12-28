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
