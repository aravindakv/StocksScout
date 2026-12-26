"""Loads the plug-ins folder and keeps up with changes to it, without a restart.

  plugins/fields/*.py          extra fields, calculated from candles   (market data and screener)
  plugins/strategies/*.py      strategies in Python                    (screener)
  plugins/strategies/*.yaml    strategies made of criteria only        (screener)

A new or changed file is checked first, in a process of its own. If it fails, the version that
worked before stays in use, and the reason appears in the status list.
"""

import hashlib
import json
import pathlib
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import structlog

from scout.common.contracts import CustomStrategy
from scout.common.rules import as_strategy, check
from scout_sdk import FIELDS, FieldScript, Strategy
from scout_sdk.check import ID, Plugin, load

log = structlog.get_logger()


@dataclass(frozen=True)
class Status:
    file: str
    state: str  # active, rejected, or "previous version active"
    provides: tuple[str, ...] = ()
    version: str = ""
    problems: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class Catalogue:
    """An unchanging picture of all plug-ins. Requests keep the one they started with."""

    strategies: dict[str, Strategy] = field(default_factory=dict)
    scripts: tuple[FieldScript, ...] = ()
    status: tuple[Status, ...] = ()

    @property
    def fields(self) -> dict[str, str]:
        return FIELDS | {s.name: s.meaning for s in self.scripts}


class PluginHost:
    def __init__(self, root: str | pathlib.Path, *, with_strategies: bool = True) -> None:
        self.root, self.with_strategies = pathlib.Path(root), with_strategies
        self.current = Catalogue()
        self._seen: dict[pathlib.Path, str] = {}
        self._good: dict[
            pathlib.Path, tuple[str, list[Plugin], tuple[str, ...]]
        ] = {}  # version, content, warnings

    def _scan(self) -> dict[pathlib.Path, str]:
        patterns = ["fields/*.py"] + (
            ["strategies/*.py", "strategies/*.yaml"] if self.with_strategies else []
        )
        paths = sorted(p for pattern in patterns for p in self.root.glob(pattern) if p.name[0] not in "._")
        return {p: hashlib.sha256(p.read_bytes()).hexdigest()[:12] for p in paths}

    def refresh(self) -> bool:
        """Looks at the folder and swaps in a new catalogue if something changed. Run it in a thread:
        the checks take seconds."""
        try:
            files = self._scan()
        except OSError as exc:  # e.g. an editor is just replacing a file; the next round sees it
            log.warning("plugin_scan_failed", error=str(exc))
            return False
        if files == self._seen and self.current.status:
            return False
        is_field = {p: p.parent.name == "fields" for p in files}
        fields_changed = {p: v for p, v in files.items() if is_field[p]} != {
            p: v for p, v in self._seen.items() if p.parent.name == "fields"
        }
        status: list[Status] = []
        scripts: dict[str, FieldScript] = {}
        self._take([p for p in files if is_field[p]], files, scripts, [], status, recheck=False)
        strategies: dict[str, Strategy] = {}
        good_fields = [p for p in files if is_field[p] and p in self._good]
        self._take(
            [p for p in files if not is_field[p]],
            files,
            strategies,
            good_fields,
            status,
            recheck=fields_changed,
        )
        self._good = {p: g for p, g in self._good.items() if p in files}
        self._seen = files
        self.current = Catalogue(dict(sorted(strategies.items())), tuple(scripts.values()), tuple(status))
        log.info("plugins_loaded", strategies=len(strategies), fields=len(scripts),
                 rejected=[s.file for s in status if s.state != "active"])  # fmt: skip
        return True

    def _take(
        self, paths: list[pathlib.Path], files: dict[pathlib.Path, str], into: dict[str, Any],
        fields: list[pathlib.Path], status: list[Status], *, recheck: bool,
    ) -> None:  # fmt: skip
        """Checks what is new, then registers every usable file under the names that it provides."""
        new = [p for p in paths if recheck or p not in self._good or self._good[p][0] != files[p]]
        verdicts = run_gate([p for p in new if p.suffix == ".py"], fields)
        for path in paths:
            problems: tuple[str, ...] = ()
            if path in new:
                verdict = verdicts.get(path, {"ok": True, "problems": [], "warnings": []})
                try:
                    if not verdict["ok"]:
                        raise ValueError(verdict["problems"][0])
                    content = self._read(path, files[path], fields)
                    self._good[path] = (files[path], content, tuple(verdict["warnings"]))
                except Exception as exc:
                    problems = (str(exc)[:500],)
                    if path in self._good and self._good[path][0] == files[path]:
                        del self._good[
                            path
                        ]  # unchanged, but a field it needs is gone: the old version is no help
            name = str(path.relative_to(self.root))
            if path not in self._good:
                status.append(Status(name, "rejected", problems=problems))
                continue
            version, content, warnings = self._good[path]
            ids = [x.id if isinstance(x, Strategy) else x.name for x in content]
            if taken := [i for i in ids if i in into]:
                status.append(
                    Status(
                        name, "rejected", problems=(f"already provided by another file: {', '.join(taken)}",)
                    )
                )
                continue
            into.update(zip(ids, content, strict=True))
            state = "previous version active" if problems else "active"
            status.append(Status(name, state, tuple(ids), version, problems, warnings))

    def _read(self, path: pathlib.Path, version: str, fields: list[pathlib.Path]) -> list[Plugin]:
        if path.suffix == ".py":
            content = load(path, version)
            wrong = FieldScript if path.parent.name == "strategies" else Strategy
            if any(isinstance(x, wrong) for x in content):
                raise ValueError("fields belong in plugins/fields, strategies in plugins/strategies")
            return content
        import yaml  # only the screener has this package

        if not ID.match(path.stem):
            raise ValueError("the file name becomes the id: use lower_case_with_underscores")
        custom = CustomStrategy(**yaml.safe_load(path.read_text()))
        if custom.parts:
            raise ValueError("combinations are saved from the web page, not written as a file")
        known = FIELDS.keys() | {
            x.name for p in fields for x in self._good[p][1] if isinstance(x, FieldScript)
        }
        check(custom.rules, known)
        if custom.rank_by not in known:
            raise ValueError(f"unknown field: {custom.rank_by}")
        return [as_strategy(path.stem, custom, version)]


def run_gate(
    paths: list[pathlib.Path], fields: list[pathlib.Path], per_file: float = 15
) -> dict[pathlib.Path, dict[str, Any]]:
    """Runs scout_sdk.check in a separate process without any of our secrets. If the process dies
    or hangs, the file it was working on is to blame; the others get another run."""
    verdicts: dict[pathlib.Path, dict[str, Any]] = {}
    while rest := [p for p in paths if p not in verdicts]:
        command = [
            sys.executable,
            "-m",
            "scout_sdk.check",
            "--json",
            *map(str, rest),
            "--fields",
            *map(str, fields),
        ]
        reason, seconds = "it stopped the check", 15 + per_file * len(rest)
        try:
            done = subprocess.run(  # noqa: S603 - our own program with file names as arguments
                command, capture_output=True, text=True, timeout=seconds, env={}, check=False
            )
            output = done.stdout
        except subprocess.TimeoutExpired as exc:
            output = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            reason = "it did not finish in time"
        for line in output.splitlines():
            try:
                verdict = json.loads(line)
                verdicts[pathlib.Path(verdict["file"])] = verdict
            except (json.JSONDecodeError, KeyError, TypeError):
                continue  # something that the plug-in printed
        if stuck := next((p for p in rest if p not in verdicts), None):
            verdicts[stuck] = {"file": str(stuck), "ok": False, "problems": [reason], "warnings": []}
    return verdicts


async def watch(host: PluginHost, every: float, after: Callable[[], None] = lambda: None) -> None:
    """Background task of a service: notice changes, never die."""
    import asyncio

    while True:
        await asyncio.sleep(every)
        try:
            if await asyncio.to_thread(host.refresh):
                after()
        except Exception:
            log.exception("plugin_refresh_failed")


__all__ = ["Catalogue", "PluginHost", "Status", "run_gate", "watch"]
