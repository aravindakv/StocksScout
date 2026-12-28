"""Keeps the running system filled with real data, without a command from you.

  python -m scout.collector.loader        runs until you stop it (scripts/loader.sh does this for you)

It looks every ten seconds whether Stock Scout answers. While it does, everything that is missing or old
is loaded: prices and holdings after the close, live prices during market hours, announcements every
hour, sizes and company accounts once a day, and the tradebooks in data/trades. A new, empty database
is filled from the beginning. If the containers are stopped, it waits.

It starts the same programs as scripts/sync.sh and the others, one at a time for Kite and one at a time
for everything else. It runs on the computer, not in Docker, because the Kite session could place orders
and must not enter a container. Signing in to Kite stays with you, once a day: kite auth login
"""

import os
import pathlib
import subprocess
import sys
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import httpx
import structlog

from scout.collector import classes
from scout.collector.live import market_open
from scout.collector.sync import Scout, last_complete_day, read_universe
from scout.common.service import configure_logging

log = structlog.get_logger()
IST = ZoneInfo("Asia/Kolkata")
PAUSE = 10.0
UNIVERSE, TRADES, ENV = pathlib.Path("data/universe.csv"), pathlib.Path("data/trades"), pathlib.Path(".env")
NEEDS_LOGIN = 2  # exit code of sync and live
AGAIN = {"sync": 15, "live": 5, "login": 10, "accounts": 360}  # minutes after a failure; others 30
PROGRAMS = {
    "sync": ["sync"], "live": ["live"], "sizes": ["downloads", "sizes"], "news": ["downloads", "news"],
    "accounts": ["downloads", "accounts"], "trades": ["imports", "trades"],
}  # fmt: skip


class Process(Protocol):
    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...


@dataclass
class Running:
    name: str
    mark: Hashable
    process: Process
    stopped: bool = False  # by the loader itself, so that is no failure


def read_env(path: pathlib.Path = ENV) -> dict[str, str]:
    if not path.exists():
        return {}
    lines = [
        x.split("=", 1) for x in path.read_text(encoding="utf-8").splitlines() if "=" in x and x[0] != "#"
    ]
    return {k.strip(): v.strip() for k, v in lines}


def kite_changed() -> float:
    """When Kite's file with the session was last written. Only its date is looked at, never its content."""
    path = pathlib.Path(os.environ.get("KITE_CONFIG") or "~/.config/kite/config.json").expanduser()
    return path.stat().st_mtime if path.exists() else 0.0


@dataclass
class Loader:
    """Decides what to start. Clock, programs and the Kite file come from outside, so it can be tested."""

    start: Callable[[str, dict[str, str]], Process]
    connect: Callable[[dict[str, str]], Scout]
    now: Callable[[], datetime] = lambda: datetime.now(IST)
    env: Callable[[], dict[str, str]] = read_env
    session: Callable[[], float] = kite_changed
    done: dict[str, Hashable] = field(default_factory=dict)
    wait: dict[str, datetime] = field(default_factory=dict)  # not before this time
    kite: Running | None = None
    web: Running | None = None
    refused: float | None = None  # the state of the Kite file with which Kite refused
    up: bool = False
    filled: bool = False  # the stocks of your list were there in the round before

    def due(self, env: dict[str, str], ready: bool) -> dict[str, Hashable]:
        """What should have been done by now, each with a mark that changes when it is due again."""
        now = self.now()
        files = tuple(sorted((p.name, p.stat().st_mtime) for p in TRADES.glob("*.csv")))
        companies = classes.SIZES.read_bytes() if classes.SIZES.exists() else b""
        marks: dict[str, Hashable] = {
            "sync": (last_complete_day(now), UNIVERSE.read_bytes(), companies, env.get("STOCKS"))
        }
        if ready:  # the others belong to stocks, so the stocks must be there first
            marks["sizes"] = now.date()
            if files:
                marks["trades"] = files
            if 7 <= now.hour < 23 or "news" not in self.done:
                marks["news"] = (now.date(), now.hour)
            if env.get("INDIANAPI_KEY"):
                marks["accounts"] = (now.date(), env["INDIANAPI_KEY"])
        open_again = {k: m for k, m in marks.items() if self.done.get(k) != m}
        return {k: m for k, m in open_again.items() if now >= self.wait.get(k, now)}

    def finished(self, r: Running) -> bool:
        code = r.process.poll()
        if code is None:
            return False
        now = self.now()
        if r.stopped:
            pass
        elif code == 0:
            self.wait.pop(r.name, None)
            self.refused = None if r.name in ("sync", "live") else self.refused
            if r.name != "live":
                self.done[r.name] = r.mark
            else:
                self.wait["live"] = now + timedelta(minutes=1)
        elif code == NEEDS_LOGIN and r.name in ("sync", "live"):
            self.refused = self.session()
            self.wait["login"] = now + timedelta(minutes=AGAIN["login"])
        else:
            self.wait[r.name] = now + timedelta(minutes=AGAIN.get(r.name, 30))
        log.info("finished", what=r.name, exit_code=code)
        return True

    def may_use_kite(self) -> bool:
        """After a refusal only a new sign-in helps, or some minutes if Kite itself was not reachable."""
        return (
            self.refused is None
            or self.session() != self.refused
            or self.now() >= self.wait.get("login", self.now())
        )

    def run(self, name: str, mark: Hashable, env: dict[str, str]) -> Running:
        log.info("started", what=name)
        return Running(name, mark, self.start(name, env))

    def tick(self) -> None:
        env = self.env()
        try:
            if not env.get("INGEST_KEY"):
                raise ValueError("there is no .env yet")
            scout = self.connect(env)
            states = scout.call("GET", "/sync-state")
        except (httpx.HTTPError, ValueError) as exc:
            if self.up:
                log.info("waiting", reason=f"Stock Scout does not answer ({type(exc).__name__})")
            self.up = False
            return
        if not self.up:
            log.info("connected", stocks=len(states))
        self.up = True
        ready = bool({s["symbol"] for s in states} & set(read_universe(UNIVERSE)))
        if self.filled and not ready:  # the database was deleted or filled with invented stocks
            self.done.clear()
            self.wait.clear()
        self.filled = ready
        if self.kite and self.finished(self.kite):
            self.kite = None
        if self.web and self.finished(self.web):
            self.web = None
        due = self.due(env, ready)
        sync = due.pop("sync", None)
        if sync and self.kite and self.kite.name == "live":
            self.kite.stopped = True
            self.kite.process.terminate()  # both together would ask Kite more often than it allows
        if not self.kite and self.may_use_kite():
            if sync:
                self.kite = self.run("sync", sync, env)
            elif ready and market_open(self.now()) and self.now() >= self.wait.get("live", self.now()):
                self.kite = self.run("live", None, env)
        if not self.web and due:
            name = next(iter(due))
            self.web = self.run(name, due[name], env)
        self.report(scout, states)

    def report(self, scout: Scout, states: list[dict[str, Any]]) -> None:
        """One line for the web page. If it cannot be delivered, nothing is lost."""
        login = self.refused is not None and not self.kite
        loading = bool(self.web or (self.kite and self.kite.name == "sync"))
        filled = sum(1 for s in states if s["last_date"])
        failed = [k for k, t in self.wait.items() if k not in ("login", "live") and t > self.now()]
        if login:
            text = "Kite wants you to sign in. Run this in a terminal: kite auth login"
        elif self.kite and self.kite.name == "sync":
            text = (
                f"Loading prices: {filled:,} of {len(states):,} stocks, the largest companies first"
                if filled < len(states)
                else "Updating prices"
            )
        elif self.web:
            text = f"Loading {self.web.name}"
        elif self.kite:
            text = "Live prices are on"
        else:
            text = f"Not loaded, will be tried again: {', '.join(failed)}" if failed else ""
        try:
            scout.call("PUT", "/loader", {"text": text, "login": login, "busy": loading})
        except httpx.HTTPError as exc:
            log.warning("page_not_told", error=type(exc).__name__)


def start(name: str, env: dict[str, str]) -> Process:
    options = [str(p) for p in sorted(TRADES.glob("*.csv"))] if name == "trades" else []
    settings = {k: env[k] for k in ("INGEST_KEY", "INDIANAPI_KEY", "STOCKS") if k in env}
    module, *fixed = PROGRAMS[name]
    return subprocess.Popen(  # noqa: S603 - fixed programs of this project
        [sys.executable, "-m", f"scout.collector.{module}", *fixed, *options],
        env=os.environ | settings | {"SCOUT_URL": address(env)},
    )


def address(env: dict[str, str]) -> str:
    return f"http://localhost:{env.get('PORT') or 8080}"


def main() -> int:
    configure_logging("loader")
    loader = Loader(start, lambda env: Scout(address(env), env["INGEST_KEY"]))
    log.info("ready", hint="waiting for docker compose up")
    try:
        while True:
            try:
                loader.tick()
            except Exception as exc:  # noqa: BLE001 - a surprise must not end a program that nobody watches
                log.error("round_failed", error=f"{type(exc).__name__}: {exc}"[:300])
            time.sleep(PAUSE)
    except KeyboardInterrupt:
        return 0
    finally:
        for r in (loader.kite, loader.web):
            if r and r.process.poll() is None:
                r.process.terminate()


if __name__ == "__main__":
    sys.exit(main())
