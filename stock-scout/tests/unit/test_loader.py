"""The loader with a clock of its own and invented programs. Nothing is really started."""

import os
from datetime import datetime, timedelta

import httpx
import pytest

from scout.collector import loader
from scout.collector.loader import IST, Loader, read_env

EVENING = datetime(2026, 12, 28, 19, 0, tzinfo=IST)  # a Monday
TRADING = datetime(2026, 12, 28, 10, 0, tzinfo=IST)


class Program:
    def __init__(self):
        self.code, self.ended = None, False

    def poll(self):
        return self.code

    def terminate(self):
        self.ended, self.code = True, -15


class World:
    """The computer: containers, database, Kite's file and the clock."""

    def __init__(self, at=EVENING):
        self.at, self.up, self.stocks, self.session = at, True, {}, 1.0
        self.env = {"INGEST_KEY": "k"}
        self.started, self.reports = [], []
        self.loader = Loader(
            self.start, lambda _: self, lambda: self.at, lambda: self.env, lambda: self.session
        )

    def start(self, name, _):
        self.started.append((name, Program()))
        return self.started[-1][1]

    def call(self, method, path, body=None):
        if not self.up:
            raise httpx.ConnectError("down")
        if method == "PUT":
            self.reports.append(body)
            return None
        return [{"symbol": s, "last_date": d} for s, d in self.stocks.items()]

    def tick(self, seconds=10, times=1):
        for _ in range(times):
            self.loader.tick()
            self.at += timedelta(seconds=seconds)

    def finish(self, name, code=0):
        program = next(p for n, p in reversed(self.started) if n == name)
        program.code = code
        if name == "sync" and code == 0:
            self.stocks = {"AAA": "2026-12-28", "BBB": "2026-12-28"}

    def names(self):
        return [n for n, _ in self.started]


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    (tmp_path / "universe.csv").write_text("Symbol\nAAA\nBBB\n")
    (tmp_path / "trades").mkdir()
    monkeypatch.setattr(loader, "UNIVERSE", tmp_path / "universe.csv")
    monkeypatch.setattr(loader, "TRADES", tmp_path / "trades")
    monkeypatch.setattr(loader.classes, "SIZES", tmp_path / "sizes.csv")
    return tmp_path


def fill(w):
    """Everything succeeds at once."""
    for _ in range(12):
        w.tick()
        for name, p in w.started:
            if p.code is None and name != "live":
                w.finish(name)


def test_an_empty_database_is_filled_in_the_right_order(folder):
    (folder / "trades" / "2025.csv").write_text("x")
    w = World()
    w.env["INDIANAPI_KEY"] = "secret"
    w.tick(times=3)
    assert w.names() == ["sync"]  # nothing else makes sense without stocks
    fill(w)
    assert w.names() == ["sync", "sizes", "trades", "news", "accounts"]
    assert w.reports[-1] == {"text": "", "login": False, "busy": False}


def test_other_downloads_do_not_wait_for_all_prices():
    w = World()
    w.tick()
    w.stocks = {"AAA": "2026-12-28", "BBB": None}  # the sync sends the list first, then the prices
    w.tick()
    assert (
        w.names() == ["sync", "sizes"]
        and w.reports[-1]["text"] == "Loading prices: 1 of 2 stocks, the largest companies first"
    )


def test_it_waits_for_the_containers_and_for_a_restart():
    w = World()
    w.up = False
    w.tick(times=5)
    assert w.names() == []
    w.up = True
    fill(w)
    before = len(w.started)
    w.up = False
    w.tick(times=3)
    w.up = True
    w.tick(times=3)
    assert len(w.started) == before  # the data is still there


def test_a_deleted_database_is_filled_again():
    w = World()
    fill(w)
    w.stocks = {}
    w.started.clear()
    fill(w)
    assert w.names() == ["sync", "sizes", "news"]


def test_a_refused_session_waits_for_the_sign_in():
    w = World()
    w.tick()
    w.finish("sync", 2)
    w.tick(times=6)
    assert w.names() == ["sync"] and w.reports[-1]["login"] and "kite auth login" in w.reports[-1]["text"]
    w.session = 2.0  # the person signed in
    w.tick()
    assert w.names() == ["sync", "sync"]


def test_without_a_sign_in_kite_is_asked_every_ten_minutes_only():
    w = World()
    for _ in range(60 * 6):  # an hour
        w.tick()
        if w.started[-1][1].code is None:
            w.finish("sync", 2)
    assert 5 <= len(w.started) <= 7


def test_a_failure_is_tried_again_later_and_named():
    w = World()
    fill(w)
    w.at += timedelta(hours=1)
    w.started.clear()
    w.tick()
    w.finish("news", 1)
    w.tick(times=2)
    assert w.names() == ["news"] and "news" in w.reports[-1]["text"]
    w.at += timedelta(minutes=30)
    w.tick()
    assert w.names() == ["news", "news"]


def test_live_prices_run_during_market_hours_and_step_aside_for_a_sync(folder):
    w = World(TRADING)
    fill(w)
    live = dict(w.started)["live"]
    assert w.names().count("live") == 1 and w.reports[-1]["text"] == "Live prices are on"
    (folder / "universe.csv").write_text("Symbol\nAAA\nBBB\nCCC\n")
    w.tick(times=2)
    assert live.ended and w.names()[-1] == "sync"
    assert w.reports[-1]["busy"]
    w.finish("sync")
    w.tick(times=2)
    assert w.names()[-1] == "live"


def test_the_next_evening_brings_the_next_prices():
    w = World()
    fill(w)
    w.started.clear()
    w.at = EVENING.replace(day=29, hour=15, minute=50)
    w.tick()
    assert "sync" not in w.names()
    w.at = EVENING.replace(day=29, hour=16, minute=1)
    w.tick()
    assert "sync" in w.names()


def test_a_list_that_kite_does_not_know_does_not_loop():
    w = World()
    w.tick()
    w.started[0][1].code = 0  # finished, but none of the stocks exist
    w.tick(times=20)
    assert w.names() == ["sync"]


def test_env_is_read_without_a_shell(tmp_path):
    p = tmp_path / ".env"
    assert read_env(p) == {}
    p.write_text("# comment=1\nPORT=8070\nINGEST_KEY=a=b\n\n")
    assert (
        read_env(p) == {"PORT": "8070", "INGEST_KEY": "a=b"}
        and loader.address(read_env(p)) == "http://localhost:8070"
    )


def test_only_the_date_of_kites_file_is_used(tmp_path, monkeypatch):
    f = tmp_path / "config.json"
    monkeypatch.setenv("KITE_CONFIG", str(f))
    assert loader.kite_changed() == 0
    f.write_text("secret")
    os.chmod(f, 0)
    assert loader.kite_changed() > 0


def test_a_new_list_of_companies_or_another_choice_starts_a_sync(folder):
    w = World()
    fill(w)
    w.started.clear()
    loader.classes.write_sizes({"NEW": "Small"}, loader.classes.SIZES)
    w.tick()
    assert w.names() == ["sync"]
    w.finish("sync")
    w.tick(times=2)
    w.env["STOCKS"] = "list"
    w.tick(times=2)
    assert w.names() == ["sync", "sync"]
