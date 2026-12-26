"""The gate that every plug-in passes before it is used.

  python -m scout_sdk.check plugins/strategies/my_idea.py

The services run the same check in a separate process, so a plug-in that crashes or never ends
cannot take a service down with it. The check finds mistakes. It is not a sandbox: a plug-in is
ordinary Python that runs inside the service afterwards, so install only code that you trust.
"""

import argparse
import ast
import dataclasses
import importlib.util
import json
import pathlib
import re
import sys
from collections.abc import Iterable
from datetime import date
from functools import lru_cache
from types import ModuleType
from typing import Any

import numpy as np
import pandas as pd

from scout_sdk.fields import FIELDS, FieldScript, compute_features
from scout_sdk.sample import candle_frame, demo_universe
from scout_sdk.strategy import Strategy

ALLOWED_IMPORTS = {
    "scout_sdk",
    "pandas",
    "numpy",
    "pydantic",
    "math",
    "statistics",
    "itertools",
    "functools",
    "typing",
}
ID = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
Plugin = Strategy | FieldScript


class Rejected(Exception):
    pass


def load(path: pathlib.Path, version: str = "") -> list[Plugin]:
    """Imports the file and returns the strategies and fields that it defines."""
    foreign = set()
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
        if isinstance(node, ast.ImportFrom):
            names = [node.module or "."]
        foreign |= {n.split(".")[0] for n in names} - ALLOWED_IMPORTS
    if foreign:
        raise Rejected(f"imports that plug-ins may not use: {', '.join(sorted(foreign))}")
    # A name of its own per version, so that a changed file is imported afresh.
    spec = importlib.util.spec_from_file_location(f"scout_plugin_{path.stem}_{version}", path)
    assert spec and spec.loader
    module = ModuleType(spec.name)
    spec.loader.exec_module(module)
    found = [v for v in vars(module).values() if isinstance(v, (Strategy, FieldScript))]
    return [dataclasses.replace(x, version=version) if isinstance(x, Strategy) else x for x in found]


@lru_cache
def sample_candles() -> dict[str, pd.DataFrame]:
    return {
        s: candle_frame(rows) for s, _, _, rows in demo_universe(date(2026, 1, 2), count=40, sessions=700)
    }


def sample_frames(extra: Iterable[FieldScript]) -> list[pd.DataFrame]:
    """What the screener would show a strategy on twenty different days."""
    features = {s: compute_features(c, extra) for s, c in sample_candles().items()}
    return [pd.DataFrame({s: f.iloc[-1 - back] for s, f in features.items()}).T for back in range(0, 400, 20)]


def check_field(f: FieldScript) -> list[str]:
    if not ID.match(f.name) or f.name in FIELDS:
        raise Rejected(f"field name '{f.name}' is taken or not in lower_case_with_underscores")
    if not f.meaning.strip():
        raise Rejected("a field needs a meaning")
    for candles in list(sample_candles().values())[:5]:
        whole = f.compute(candles.copy())
        if not isinstance(whole, pd.Series) or not whole.index.equals(candles.index):
            raise Rejected("compute must return one value for each candle")
        whole = whole.astype(float)
        if np.isinf(whole).any():
            raise Rejected("compute returned infinity; replace it with NaN")
        # Cutting off the future must not change the past.
        for cut in (300, 450, 699):
            short = f.compute(candles.iloc[:cut].copy()).astype(float)
            if not np.allclose(short.iloc[-50:], whole.iloc[cut - 50 : cut], equal_nan=True, rtol=1e-6):
                raise Rejected(
                    "the field looks into the future: its past values change when later candles arrive"
                )
    return [] if whole.notna().any() else ["the field has no value anywhere in the sample data"]


def check_strategy(s: Strategy, extra: Iterable[FieldScript]) -> list[str]:
    if not ID.match(s.id):
        raise Rejected(f"id '{s.id}' must be lower_case_with_underscores")
    if not (s.name.strip() and s.idea.strip() and s.risk.strip()):
        raise Rejected("name, idea and risk must not be empty")
    known = FIELDS.keys() | {f.name for f in extra}
    if unknown := {s.rank_by, *s.evidence} - known:
        raise Rejected(f"unknown fields: {', '.join(sorted(unknown))}")
    for pattern in s.keywords:
        re.compile(pattern)
    settings = s.params.model_json_schema().get("properties", {})
    if bad := [k for k, v in settings.items() if "default" not in v or "description" not in v]:
        raise Rejected(f"these settings need a default and a description: {', '.join(bad)}")
    p, matches, rows = s.params(), 0, 0
    frames = sample_frames(extra)
    for f in [*frames, frames[0] * np.nan, frames[0].iloc[:0]]:  # also: all values missing, and no stocks
        before = f.copy()
        mask = s.screen(f, p)
        if not isinstance(mask, pd.Series) or not mask.index.equals(f.index):
            raise Rejected("screen must return one True or False for each stock")
        if not set(mask.dropna().unique()) <= {True, False}:
            raise Rejected("screen must return True or False only")
        if not f.equals(before):
            raise Rejected("screen changed the data it was given")
        if not mask.equals(s.screen(f, p)):
            raise Rejected("screen gives different results for the same data")
        matches, rows = matches + int(mask.fillna(False).sum()), rows + len(f)
    if matches == 0:
        return ["it matched nothing in the sample data"]
    return ["it matched more than half of the sample data"] if matches > rows / 2 else []


def check_file(path: pathlib.Path, extra: list[FieldScript]) -> dict[str, Any]:
    try:
        found = load(path)
        if not found:
            raise Rejected("no @strategy and no @field in this file")
        warnings = [
            w
            for x in found
            for w in (check_field(x) if isinstance(x, FieldScript) else check_strategy(x, extra))
        ]
        return {"file": str(path), "ok": True, "problems": [], "warnings": warnings}
    except Exception as exc:  # whatever a plug-in raises is a reason to reject it
        text = str(exc) if isinstance(exc, Rejected) else f"{type(exc).__name__}: {exc}"
        return {"file": str(path), "ok": False, "problems": [text[:500]], "warnings": []}


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("files", nargs="+", type=pathlib.Path)
    parser.add_argument(
        "--fields", nargs="*", type=pathlib.Path, help="field scripts that the strategies rely on"
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    fields = (
        args.fields if args.fields is not None else sorted(pathlib.Path("plugins/fields").glob("[!_.]*.py"))
    )
    extra = [x for path in fields for x in load(path) if isinstance(x, FieldScript)]
    ok = True
    for path in args.files:
        verdict = check_file(path, extra)
        ok &= verdict["ok"]
        if args.json:
            print(json.dumps(verdict), flush=True)  # line by line, so the caller sees how far it got
        else:
            print(f"{'OK      ' if verdict['ok'] else 'REJECTED'} {path}")
            for line in verdict["problems"] + [f"warning: {w}" for w in verdict["warnings"]]:
                print(f"         {line}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
