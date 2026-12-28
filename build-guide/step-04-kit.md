# Step 4: The kit for strategies

**Goal:** turn candles into figures such as RSI, and load rules from a folder while the program runs.

**More about it:** `docs/04-market-data.md`, section 1, and `docs/06-strategies.md`, section 2

## Create

The kit is all that a strategy may use. The first file already exists and is empty; fill it.

**`scout_sdk/__init__.py`**

```python
"""Everything a plug-in needs, and all that it may import from this project.

The kit knows nothing about the services, and plug-ins know nothing but the kit. Either side can
therefore change without breaking the other.
"""

from scout_sdk.fields import FIELDS, FieldScript, field
from scout_sdk.strategy import Params, Strategy, strategy

__all__ = ["FIELDS", "FieldScript", "Params", "Strategy", "field", "strategy"]
```


**`scout_sdk/strategy.py`**

```python
"""What a strategy is."""

from collections.abc import Callable
from dataclasses import dataclass

import pandas as pd
from pydantic import BaseModel, ConfigDict


class Params(BaseModel):
    """Base for strategy settings: unknown names are rejected and every value has a default."""

    model_config = ConfigDict(extra="forbid")


# A strategy looks at one row per stock and answers True or False for each.
Screen = Callable[..., pd.Series]


@dataclass(frozen=True)
class Strategy:
    id: str
    name: str
    idea: str  # what the screen looks for, in plain words
    risk: str  # how it typically goes wrong
    params: type[Params]
    rank_by: str
    descending: bool
    evidence: tuple[str, ...]  # fields shown next to each match
    screen: Screen
    keywords: tuple[str, ...] = ()  # patterns that lead a question here when no language model is used
    version: str = ""  # fingerprint of the file, filled in by the loader


def strategy(
    *, id: str, name: str, idea: str, risk: str, rank_by: str, descending: bool, evidence: tuple[str, ...],
    params: type[Params] = Params, keywords: tuple[str, ...] = (),
) -> Callable[[Screen], Strategy]:  # fmt: skip
    """Turns a function into a Strategy. The loader finds it because it is defined in the file."""

    def wrap(fn: Screen) -> Strategy:
        return Strategy(id, name, idea, risk, params, rank_by, descending, evidence, fn, keywords)

    return wrap
```


The fields. **No look-ahead:** the value for a day may use only candles up to that day. Otherwise every backtest would look brilliant and be worthless.

**`scout_sdk/fields.py`**

```python
"""Turns daily candles into the fields that strategies filter on, and lets plug-ins add more.

Rules for this file:
  * Row t may use candles up to and including t, never later ones (tests enforce it).
  * Percentages are in percent: 5.0 means 5%.
  * A value without enough history is NaN, and a NaN never matches a criterion.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass

import numpy as np
import pandas as pd

# field name -> meaning. The API, the web page and the planner agent all read this table.
FIELDS: dict[str, str] = {
    "close": "Closing price, ₹",
    "change_pct": "Change from the previous close, %",
    "volume": "Shares traded",
    "turnover_cr_20d": "Average daily traded value over 20 sessions, ₹ crore",
    "vol_ratio_20d": "Volume divided by the average of the previous 20 sessions",
    "sma20": "20-day simple moving average",
    "sma50": "50-day simple moving average",
    "sma200": "200-day simple moving average",
    "pct_from_sma50": "Close relative to the 50-day average, %",
    "pct_from_sma200": "Close relative to the 200-day average, %",
    "sma200_slope_20d": "Change in the 200-day average over 20 sessions, %",
    "sessions_below_sma200": "Consecutive sessions closed below the 200-day average (0 if above)",
    "sessions_above_sma200": "Consecutive sessions closed at or above the 200-day average (0 if below)",
    "sessions_since_golden_cross": "Sessions since the 50-day average last crossed above the 200-day",
    "rsi14": "Relative strength index, 14 sessions (Wilder)",
    "macd": "MACD line (12, 26)",
    "macd_signal": "MACD signal line (9)",
    "sessions_since_macd_cross": "Sessions since MACD last crossed above its signal line",
    "atr_pct": "Average true range, 14 sessions, % of close",
    "bb_width": "Bollinger band width (20, 2), % of the 20-day average",
    "bb_width_rank_126d": "Percentile of the band width within the last 126 sessions, 0-100",
    "zscore_20d": "Distance of close from its 20-day average, in standard deviations",
    "donchian_high_20d": "Highest high of the previous 20 sessions",
    "high_52w": "Highest high of the last 252 sessions",
    "low_52w": "Lowest low of the last 252 sessions",
    "pct_from_52w_high": "Close relative to the 52-week high, % (0 or negative)",
    "pct_from_52w_low": "Close relative to the 52-week low, % (0 or positive)",
    "ath": "Highest high in the stored history",
    "pct_from_ath": "Close relative to the all-time high, % (0 or negative)",
    "sessions_since_ath": "Sessions since the all-time high was set",
    "ret_5d": "Return over 5 sessions, %",
    "ret_21d": "Return over 21 sessions, %",
    "ret_63d": "Return over 63 sessions, %",
    "ret_252d": "Return over 252 sessions, %",
    "mom_12_1": "Return from 252 to 21 sessions ago, %",
    "volatility_63d": "Annualised volatility of daily returns over 63 sessions, %",
    "history_sessions": "Number of candles stored for this stock",
}


@dataclass(frozen=True)
class FieldScript:
    """An extra field from a plug-in: one value per candle, calculated from the candles so far."""

    name: str
    meaning: str
    compute: Callable[[pd.DataFrame], pd.Series]


def field(name: str, meaning: str) -> Callable[[Callable[[pd.DataFrame], pd.Series]], FieldScript]:
    def wrap(fn: Callable[[pd.DataFrame], pd.Series]) -> FieldScript:
        return FieldScript(name, meaning, fn)

    return wrap


def _streak(condition: pd.Series) -> pd.Series:
    """Length of the current run of True, per row."""
    groups = (~condition).cumsum()
    return condition.astype(int).groupby(groups).cumsum()


def _since(event: pd.Series) -> pd.Series:
    """Sessions since the event was last True (0 on the day itself, NaN if it never was)."""
    position = pd.Series(np.arange(len(event), dtype=float), index=event.index)
    return position - position.where(event).ffill()


def _crossed_above(a: pd.Series, b: pd.Series) -> pd.Series:
    return (a > b) & (a.shift(1) <= b.shift(1))


def compute_features(c: pd.DataFrame, extra: Iterable[FieldScript] = ()) -> pd.DataFrame:
    """`c` has columns open, high, low, close, volume and an ascending date index."""
    close, high, low, volume = c["close"], c["high"], c["low"], c["volume"].astype(float)
    f = pd.DataFrame(index=c.index)

    f["close"] = close
    f["change_pct"] = close.pct_change() * 100
    f["volume"] = volume
    f["turnover_cr_20d"] = (close * volume).rolling(20).mean() / 1e7
    f["vol_ratio_20d"] = volume / volume.shift(1).rolling(20).mean().replace(0, np.nan)

    for n in (20, 50, 200):
        f[f"sma{n}"] = close.rolling(n).mean()
    f["pct_from_sma50"] = (close / f["sma50"] - 1) * 100
    f["pct_from_sma200"] = (close / f["sma200"] - 1) * 100
    f["sma200_slope_20d"] = (f["sma200"] / f["sma200"].shift(20) - 1) * 100
    known = f["sma200"].notna()
    f["sessions_below_sma200"] = _streak(close < f["sma200"]).where(known)
    f["sessions_above_sma200"] = _streak(close >= f["sma200"]).where(known)
    f["sessions_since_golden_cross"] = _since(_crossed_above(f["sma50"], f["sma200"]))

    change = close.diff()
    gain = change.clip(lower=0).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    loss = (-change.clip(upper=0)).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    f["rsi14"] = (100 * gain / (gain + loss).replace(0, np.nan)).where(gain.notna())

    fast = close.ewm(span=12, min_periods=26, adjust=False).mean()
    slow = close.ewm(span=26, min_periods=26, adjust=False).mean()
    f["macd"] = fast - slow
    f["macd_signal"] = f["macd"].ewm(span=9, min_periods=9, adjust=False).mean()
    f["sessions_since_macd_cross"] = _since(_crossed_above(f["macd"], f["macd_signal"]))

    previous = close.shift(1)
    true_range = pd.concat([high - low, (high - previous).abs(), (low - previous).abs()], axis=1).max(axis=1)
    f["atr_pct"] = true_range.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean() / close * 100
    std20 = close.rolling(20).std(ddof=0)
    f["bb_width"] = 4 * std20 / f["sma20"] * 100
    f["bb_width_rank_126d"] = f["bb_width"].rolling(126).rank(pct=True) * 100
    f["zscore_20d"] = (close - f["sma20"]) / std20.replace(0, np.nan)
    f["donchian_high_20d"] = high.shift(1).rolling(20).max()

    f["high_52w"] = high.rolling(252).max()
    f["low_52w"] = low.rolling(252).min()
    f["pct_from_52w_high"] = (close / f["high_52w"] - 1) * 100
    f["pct_from_52w_low"] = (close / f["low_52w"] - 1) * 100
    f["ath"] = high.cummax()
    f["pct_from_ath"] = (close / f["ath"] - 1) * 100
    f["sessions_since_ath"] = _since(high >= f["ath"])

    for n in (5, 21, 63, 252):
        f[f"ret_{n}d"] = (close / close.shift(n) - 1) * 100
    f["mom_12_1"] = (close.shift(21) / close.shift(252) - 1) * 100
    f["volatility_63d"] = close.pct_change().rolling(63).std() * np.sqrt(252) * 100
    f["history_sessions"] = np.arange(1, len(c) + 1, dtype=float)
    f = f[list(FIELDS)]
    for script in extra:
        f[script.name] = script.compute(c.copy()).astype(float)  # a copy: a script cannot alter the candles
    return f.replace([np.inf, -np.inf], np.nan)


def snapshot_rows(f: pd.DataFrame, *, daily: int = 5, weekly_years: int = 5) -> pd.DataFrame:
    """Rows worth storing: the last few sessions, plus the last session of every week for backtests."""
    recent = f.iloc[-daily:]
    cutoff = f.index[-1] - pd.DateOffset(years=weekly_years)
    old = f[f.index > cutoff]
    week = old.index.to_period("W")
    weekly = old[~week.duplicated(keep="last")]
    out = pd.concat([weekly, recent])
    return out[~out.index.duplicated()].sort_index()
```


Invented stocks, so that you can test at any time without a login:

**`scout_sdk/sample.py`**

```python
"""Invented stocks for development and tests. None of them exists, and the prices mean nothing."""

from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd

Candle = tuple[str, float, float, float, float, int]
DemoStock = tuple[str, str, int, list[Candle]]


def demo_candles(seed: int, end: date, sessions: int = 1600) -> list[Candle]:
    """A random walk whose drift and volatility change every few months, so all strategies find something."""
    rng = np.random.default_rng(seed)
    days = pd.bdate_range(end=end, periods=sessions)
    regimes = int(np.ceil(sessions / 90))
    drift = np.repeat(rng.normal(0.0004, 0.0016, regimes), 90)[:sessions]
    vol = np.repeat(rng.uniform(0.008, 0.026, regimes), 90)[:sessions]
    close = rng.uniform(80, 3000) * np.exp(np.cumsum(drift + vol * rng.standard_normal(sessions)))
    open_ = np.r_[close[0], close[:-1]] * np.exp(rng.normal(0, 0.003, sessions))
    high = np.maximum(open_, close) * (1 + rng.exponential(0.006, sessions))
    low = np.minimum(open_, close) * (1 - rng.exponential(0.006, sessions))
    volume = rng.lognormal(13.5, 0.5, sessions) * (1 + 40 * np.abs(close / open_ - 1))
    return [
        (f"{d:%Y-%m-%d}", round(o, 2), round(h, 2), round(lo, 2), round(c, 2), int(v))
        for d, o, h, lo, c, v in zip(days, open_, high, low, close, volume, strict=True)
    ]


def demo_universe(end: date, count: int = 60, sessions: int = 1600) -> list[DemoStock]:
    return [
        (
            f"DEMO{i:02d}",
            f"Demo Company {i:02d} (invented)",
            900_000 + i,
            demo_candles(1000 + i, end, sessions),
        )
        for i in range(1, count + 1)
    ]


def demo_minutes(candles: list[Candle], days: int = 5) -> list[Candle]:
    """Steps of five minutes for the last days, which begin and end like the candles of those days."""
    bars: list[Candle] = []
    for day, o, h, lo, c, v in candles[-days:]:
        rng = np.random.default_rng(int(o * 100))
        steps = rng.standard_normal(75).cumsum()
        steps -= np.linspace(0, steps[-1], 75)  # back to zero at the end, so the day closes where it should
        path = np.linspace(o, c, 76)
        path[1:] = np.clip(path[1:] + steps / (np.abs(steps).max() or 1) * (h - lo) * 0.45, lo, h)
        starts = pd.date_range(f"{day} 09:15", periods=75, freq="5min", tz="Asia/Kolkata")
        share = rng.dirichlet(np.linspace(2, 1, 75)) * v
        for i, at in enumerate(starts):
            a, b = float(path[i]), float(path[i + 1])
            top, low = min(h, max(a, b) * 1.0005), max(lo, min(a, b) * 0.9995)
            bars.append(
                (at.isoformat(), round(a, 2), round(top, 2), round(low, 2), round(b, 2), int(share[i]))
            )
    return bars


def demo_holdings(universe: list[DemoStock]) -> list[dict[str, Any]]:
    return [
        {
            "symbol": s,
            "quantity": 10 * (i + 1),
            "average_price": round(c[-1][4] * 0.9, 2),
            "last_price": c[-1][4],
        }
        for i, (s, _, _, c) in enumerate(universe[:4])
    ]


DEMO_SECTORS = (
    "Financial Services",
    "Information Technology",
    "Healthcare",
    "Power",
    "Consumer Durables",
    "Chemicals",
)


def demo_classes(universe: list[DemoStock]) -> list[dict[str, str]]:
    """Invented sectors and sizes: the first third is large, the next mid, the rest small."""
    third = max(1, len(universe) // 3)
    return [
        {"symbol": s, "sector": DEMO_SECTORS[i % 6], "size": ("Large", "Mid", "Small")[min(i // third, 2)]}
        for i, (s, _, _, _) in enumerate(universe)
    ]


def demo_trades(universe: list[DemoStock]) -> list[dict[str, Any]]:
    """Purchases behind the invented holdings, one of each kind: held for more than a year; long-term in
    about a month; half and half. The fourth holding has none, as if a file were missing."""
    out = []
    for h, ages in zip(demo_holdings(universe), ((500,), (335,), (500, 100), ()), strict=False):
        end = date.fromisoformat(next(c for s, _, _, c in universe if s == h["symbol"])[-1][0])
        out += [
            {
                "trade_id": f"{h['symbol']}-{n}", "symbol": h["symbol"], "day": f"{end - timedelta(days=age)}",
                "side": "buy", "quantity": h["quantity"] / len(ages), "price": h["average_price"],
            }
            for n, age in enumerate(ages)
        ]  # fmt: skip
    return out


def candle_frame(rows: list[Candle]) -> pd.DataFrame:
    """Candles in the form that field scripts receive."""
    frame = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])
    frame.index = pd.DatetimeIndex(pd.to_datetime(frame.pop("date")))
    return frame
```


The gate tries every plug-in on invented stocks before it is used:

**`scout_sdk/check.py`**

```python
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
```


Criteria as data, and the host that watches the folder:

**`scout/common/rules.py`**

```python
"""Evaluates user-written criteria. Rules are data, never code: nothing here calls eval()."""

import operator
from collections.abc import Iterable
from typing import Any

import pandas as pd

from scout.common.contracts import AllOf, AnyOf, Condition, CustomStrategy, Rule
from scout_sdk import Params, Strategy

OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}
MAX_CONDITIONS, MAX_DEPTH = 40, 5


class RuleError(ValueError):
    """The rule is well formed but cannot be used, e.g. it names an unknown field."""


def conditions(rules: Iterable[Rule], depth: int = 1) -> list[Condition]:
    if depth > MAX_DEPTH:
        raise RuleError(f"rules are nested deeper than {MAX_DEPTH} levels")
    found: list[Condition] = []
    for rule in rules:
        if isinstance(rule, Condition):
            found.append(rule)
        else:
            found += conditions(rule.all if isinstance(rule, AllOf) else rule.any, depth + 1)
    return found


def names_in(rules: list[Rule]) -> list[str]:
    """Every field that the rules mention, in order."""
    return [n for c in conditions(rules) for n in (c.field, c.other) if n]


def check(rules: list[Rule], known: Iterable[str]) -> None:
    flat, known = conditions(rules), set(known)
    if len(flat) > MAX_CONDITIONS:
        raise RuleError(f"more than {MAX_CONDITIONS} conditions")
    if unknown := {n for c in flat for n in (c.field, c.other) if n and n not in known}:
        raise RuleError(f"unknown field: {', '.join(sorted(unknown))}")


def evaluate(rule: Rule, f: pd.DataFrame) -> pd.Series:
    """True for each stock that satisfies the rule. Missing values never satisfy a condition."""
    if isinstance(rule, (AllOf, AnyOf)):
        parts = [evaluate(r, f) for r in (rule.all if isinstance(rule, AllOf) else rule.any)]
        result = parts[0]
        for part in parts[1:]:
            result = result & part if isinstance(rule, AllOf) else result | part
        return result
    left = f[rule.field]
    if rule.op == "between":
        return left.between(rule.low, rule.high)
    right: Any = f[rule.other] * rule.multiplier if rule.other else rule.value
    return OPS[rule.op](left, right).fillna(False).astype(bool)


def match_all(items: list[Rule], f: pd.DataFrame) -> pd.Series:
    mask = pd.Series(True, index=f.index)
    for rule in items:
        mask &= evaluate(rule, f)
    return mask


def as_strategy(id: str, c: CustomStrategy, version: str) -> Strategy:
    """Wraps criteria so that they behave like a strategy written in Python."""
    return Strategy(
        id=id,
        name=c.name,
        idea=c.idea,
        risk=c.risk,
        params=Params,
        rank_by=c.rank_by,
        descending=c.descending,
        evidence=tuple(dict.fromkeys(["close", *names_in(c.rules), c.rank_by])),
        screen=lambda f, _: match_all(c.rules, f),
        keywords=tuple(c.keywords),
        version=version,
    )
```


**`scout/common/plugins.py`**

```python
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
```


An example of a field of your own:

**`plugins/fields/up_days_ratio_20d.py`**

```python
import pandas as pd

from scout_sdk import field


@field("up_days_ratio_20d", "Share of the last 20 sessions that closed higher than the day before, 0 to 1")
def compute(c: pd.DataFrame) -> pd.Series:
    return (c["close"].diff() > 0).where(c["close"].diff().notna()).astype(float).rolling(20).mean()
```


The tests:

**`tests/samples.py`**

```python
"""Invented prices for tests. Needs nothing but the kit."""

from datetime import date

import numpy as np
import pandas as pd

from scout_sdk.fields import compute_features
from scout_sdk.sample import candle_frame, demo_universe

END = date(2026, 12, 18)


def candles(close, *, volume=1_000_000.0, spread=0.0) -> pd.DataFrame:
    close = np.asarray(close, dtype=float)
    index = pd.bdate_range(end=END, periods=len(close))
    return pd.DataFrame(
        {
            "open": close,
            "high": close * (1 + spread),
            "low": close * (1 - spread),
            "close": close,
            "volume": volume,
        },
        index=index,
    )


def demo_frames(count=60, sessions=900) -> dict[str, pd.DataFrame]:
    return {s: compute_features(candle_frame(rows)) for s, _, _, rows in demo_universe(END, count, sessions)}
```


**`tests/unit/test_features.py`**

```python
import numpy as np
import pandas as pd
import pytest

from scout_sdk.fields import FIELDS, compute_features, snapshot_rows
from tests.samples import candles, demo_frames


def last(close, **kw) -> pd.Series:
    return compute_features(candles(close, **kw)).iloc[-1]


def test_simple_values_by_hand():
    f = last(range(1, 301))
    assert f["sma20"] == pytest.approx(np.mean(range(281, 301)))
    assert f["sma200"] == pytest.approx(np.mean(range(101, 301)))
    assert f["ath"] == 300 and f["pct_from_ath"] == 0 and f["sessions_since_ath"] == 0
    assert f["rsi14"] == pytest.approx(100)  # it only ever rose
    assert f["ret_5d"] == pytest.approx((300 / 295 - 1) * 100)
    assert f["mom_12_1"] == pytest.approx((279 / 48 - 1) * 100)
    assert f["turnover_cr_20d"] == pytest.approx(np.mean(range(281, 301)) * 1_000_000 / 1e7)


def test_sessions_below_sma200_counts_the_current_streak_only():
    f = compute_features(candles([100] * 250 + [90] * 3 + [130] + [80] * 7))
    assert f["sessions_below_sma200"].iloc[-1] == 7
    assert f["sessions_above_sma200"].iloc[-8] == 1


def test_golden_cross_is_dated_correctly():
    f = compute_features(candles([100] * 210 + [90] * 60 + [140] * 60))
    crossed = (f["sma50"] > f["sma200"]) & (f["sma50"].shift(1) <= f["sma200"].shift(1))
    day = np.flatnonzero(crossed.to_numpy())[-1]
    assert f["sessions_since_golden_cross"].iloc[-1] == len(f) - 1 - day


def test_rsi_matches_a_direct_wilder_loop():
    close = np.random.default_rng(1).normal(0, 1, 200).cumsum() + 500
    d = np.diff(close)
    gain, loss = max(d[0], 0), max(-d[0], 0)
    for x in d[1:]:
        gain, loss = (gain * 13 + max(x, 0)) / 14, (loss * 13 + max(-x, 0)) / 14
    assert last(close)["rsi14"] == pytest.approx(100 - 100 / (1 + gain / loss))


@pytest.mark.parametrize("cut", [260, 400, 777])
def test_no_look_ahead(cut):
    """Features of day t must not change when later candles arrive. This test guards every backtest."""
    close = 100 * np.exp(np.random.default_rng(7).normal(0, 0.02, 900).cumsum())
    data = candles(close, spread=0.01)
    whole, prefix = compute_features(data), compute_features(data.iloc[:cut])
    pd.testing.assert_series_equal(whole.iloc[cut - 1], prefix.iloc[-1])


def test_short_history_gives_nan_not_numbers():
    f = last(range(1, 101))
    assert np.isnan(f["sma200"]) and np.isnan(f["sessions_below_sma200"]) and np.isnan(f["high_52w"])


def test_flat_price_and_zero_volume_do_not_produce_infinity():
    f = compute_features(candles([100] * 300, volume=0))
    assert not np.isinf(f.to_numpy()).any()


def test_a_close_below_sma200_is_always_below_the_all_time_high():
    """Why strategy 1 asks for a distance from the high: 'below the high' alone would add nothing."""
    for f in demo_frames(20).values():
        below = f[f["sessions_below_sma200"] > 0]
        assert (below["pct_from_ath"] < 0).all()


def test_snapshots_keep_recent_days_and_week_ends():
    rows = snapshot_rows(compute_features(candles(range(1, 1001))))
    assert list(rows.columns) == list(FIELDS)
    assert rows.index.is_unique and rows.index.is_monotonic_increasing
    assert len(rows) == pytest.approx(1000 / 5 + 5, abs=2)
```


**`tests/unit/test_rules.py`**

```python
import numpy as np
import pandas as pd
import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import TypeAdapter, ValidationError

from scout.common.contracts import Rule
from scout.common.rules import RuleError, check, evaluate

F = pd.DataFrame(
    {"close": [100, 50, np.nan], "sma200": [90, 60, 70], "rsi14": [30, 70, 50]}, index=list("ABC")
)
rule = TypeAdapter(Rule).validate_python


def hits(r) -> list[str]:
    return list(F.index[evaluate(rule(r), F)])


def test_operators():
    assert hits({"field": "close", "op": ">", "value": 60}) == ["A"]
    assert hits({"field": "close", "op": "<", "other": "sma200"}) == ["B"]
    assert hits({"field": "rsi14", "op": "between", "low": 40, "high": 60}) == ["C"]


def test_nesting():
    r = {"any": [{"field": "rsi14", "op": "<", "value": 40},
                 {"all": [{"field": "rsi14", "op": ">", "value": 60}, {"field": "close", "op": "<", "value": 60}]}]}  # fmt: skip
    assert hits(r) == ["A", "B"]


def test_missing_values_never_match():
    assert "C" not in hits({"field": "close", "op": ">", "value": 0})
    assert "C" not in hits({"field": "close", "op": "<=", "value": 1e9})


@pytest.mark.parametrize(
    "bad",
    [
        {"field": "close", "op": ">"},
        {"field": "close", "op": ">", "value": 1, "other": "sma200"},
        {"field": "close", "op": "between", "low": 5, "high": 1},
        {"field": "close", "op": "==", "value": 1},
        {"field": "__import__('os')", "op": ">", "value": 1},
        {"all": []},
    ],
)
def test_malformed_rules_are_rejected(bad):
    with pytest.raises(ValidationError):
        rule(bad)


def test_unknown_field_and_deep_nesting():
    with pytest.raises(RuleError, match="pe_ratio"):
        check([rule({"field": "pe_ratio", "op": "<", "value": 20})], F.columns)
    deep = {"field": "close", "op": ">", "value": 1}
    for _ in range(8):
        deep = {"all": [deep]}
    with pytest.raises(RuleError, match="nested"):
        check([rule(deep)], F.columns)


@given(st.floats(-1e6, 1e6), st.sampled_from(["<", "<=", ">", ">="]))
def test_agrees_with_python(value, op):
    got = evaluate(rule({"field": "rsi14", "op": op, "value": value}), F)
    assert list(got) == [eval(f"{x} {op} {value!r}") for x in F["rsi14"]]
```


**`tests/unit/test_plugins.py`**

```python
"""Drop a file in, change it, break it, remove it: the host must cope with all of it."""

import ast
import pathlib
import textwrap

import pytest

from scout.common.plugins import PluginHost, run_gate
from scout_sdk.check import check_file

GOOD = """
import pandas as pd
from pydantic import Field
from scout_sdk import Params, strategy

class P(Params):
    limit: float = Field(default={limit}, description="RSI below this")

@strategy(id="{id}", name="Low RSI", idea="Low RSI.", risk="It can stay low.", params=P,
          rank_by="rsi14", descending=False, evidence=("close", "rsi14"))
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    {body}
"""
BODY = 'return f["rsi14"] < p.limit'
FIELD = """
import pandas as pd
from scout_sdk import field

@field("{name}", "A test field")
def compute(c: pd.DataFrame) -> pd.Series:
    return {body}
"""


def strategy_file(id="low_rsi", limit=35, body=BODY):
    return GOOD.format(id=id, limit=limit, body=textwrap.indent(body, "    ").strip())


@pytest.fixture
def host(tmp_path):
    (tmp_path / "strategies").mkdir()
    (tmp_path / "fields").mkdir()
    return PluginHost(tmp_path)


def put(host, name, text):
    (host.root / name).write_text(text)
    assert host.refresh()
    return next(s for s in host.current.status if s.file == name)


def test_life_of_a_plugin(host):
    host.refresh()
    assert host.current.strategies == {}
    first = put(host, "strategies/a.py", strategy_file())
    assert first.state == "active" and first.provides == ("low_rsi",)
    assert host.refresh() is False  # nothing changed, nothing to do

    second = put(host, "strategies/a.py", strategy_file(limit=20))
    assert second.version != first.version
    assert host.current.strategies["low_rsi"].params().limit == 20
    assert host.current.strategies["low_rsi"].version == second.version

    broken = put(host, "strategies/a.py", "def broken(")
    assert broken.state == "previous version active" and "SyntaxError" in broken.problems[0]
    assert host.current.strategies["low_rsi"].params().limit == 20  # the good one still works

    (host.root / "strategies/a.py").unlink()
    assert host.refresh() and host.current.strategies == {}


def test_a_request_keeps_the_catalogue_it_started_with(host):
    put(host, "strategies/a.py", strategy_file())
    during = host.current
    (host.root / "strategies/a.py").unlink()
    host.refresh()
    assert "low_rsi" in during.strategies and "low_rsi" not in host.current.strategies


def test_two_files_cannot_claim_the_same_id(host):
    put(host, "strategies/a.py", strategy_file())
    assert "already provided" in put(host, "strategies/b.py", strategy_file(limit=10)).problems[0]
    assert host.current.strategies["low_rsi"].params().limit == 35


def test_yaml_strategy(host):
    text = "name: Oversold\nidea: x\nrules:\n  - {field: rsi14, op: '<', value: 30}\nrank_by: rsi14\n"
    assert put(host, "strategies/oversold.yaml", text).state == "active"
    assert (
        "pe_ratio"
        in put(host, "strategies/oversold.yaml", text.replace("rsi14, op", "pe_ratio, op")).problems[0]
    )


def test_strategy_can_use_a_field_from_another_plugin(host):
    needs_it = strategy_file(body='return f["gap"] > 0').replace('"close", "rsi14"', '"close", "gap"')
    assert put(host, "strategies/a.py", needs_it).problems == ("unknown fields: gap",)
    put(host, "fields/gap.py", FIELD.format(name="gap", body='c["open"] / c["close"].shift(1) - 1'))
    assert (
        "low_rsi" in host.current.strategies and "gap" in host.current.fields
    )  # accepted without touching it
    (host.root / "fields/gap.py").unlink()
    host.refresh()
    assert host.current.strategies == {}  # and gone together with its field


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"body": 'import os\nreturn f["rsi14"] < 1'}, "may not use: os"),
        ({"body": 'return f["pe_ratio"] < 10'}, "KeyError"),
        ({"body": "return True"}, "one True or False for each"),
        ({"body": 'return f["rsi14"]'}, "True or False only"),
        ({"body": 'f["rsi14"] = 1\nreturn f["rsi14"] > 0'}, "changed the data"),
        ({"body": 'return f["rsi14"].sample(frac=1) < 50'}, "one True or False for each"),
        ({"body": 'return f["rsi14"] < f["rsi14"].iloc[0]'}, "IndexError"),  # breaks when no stock is left
        ({"id": "Bad Id"}, "lower_case"),
    ],
)
def test_gate_rejects(tmp_path, change, reason):
    p = tmp_path / "x.py"
    p.write_text(strategy_file(**change))
    verdict = check_file(p, [])
    assert not verdict["ok"] and reason in verdict["problems"][0]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ('c["close"].shift(-1)', "looks into the future"),
        ('c["close"] / c["close"].max()', "looks into the future"),
        ('c["close"].iloc[5:]', "one value for each candle"),
        ('c["close"] / 0', "infinity"),
    ],
)
def test_gate_rejects_bad_fields(tmp_path, body, reason):
    p = tmp_path / "x.py"
    p.write_text(FIELD.format(name="test_field", body=body))
    assert reason in check_file(p, [])["problems"][0]


def test_a_plugin_that_hangs_or_kills_the_check_is_blamed_alone(tmp_path):
    texts = {
        "a.py": strategy_file("aaa"),
        "b.py": strategy_file("bbb", body="while True: pass"),
        "c.py": strategy_file("ccc", body="raise SystemExit(0)"),
        "d.py": strategy_file("ddd"),
    }
    for name, text in texts.items():
        (tmp_path / name).write_text(text)
    paths = [tmp_path / n for n in texts]
    verdicts = run_gate(paths, [], per_file=1)
    assert [verdicts[p]["ok"] for p in paths] == [True, False, False, True]
    assert "in time" in verdicts[paths[1]]["problems"][0]


def test_the_modules_stay_separate():
    """Plug-ins may import the kit, the kit may not import the services. This keeps both replaceable."""

    def imported(path):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                yield from (a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                yield (node.module or "").split(".")[0]

    for path in [*pathlib.Path("plugins").rglob("*.py"), *pathlib.Path("scout_sdk").glob("*.py")]:
        assert "scout" not in set(imported(path)), path
```


## Test this step

```bash test
.venv/bin/python -m pytest -q tests/unit/test_features.py tests/unit/test_rules.py tests/unit/test_plugins.py
```

Expected: `41 passed`, after up to a minute. The gate starts a separate process for each file, which takes time.

## Try it by hand

Calculate the figures of an invented stock:

```bash
.venv/bin/python -c "
from datetime import date
from scout_sdk.fields import compute_features
from scout_sdk.sample import candle_frame, demo_candles
f = compute_features(candle_frame(demo_candles(1, date(2026, 12, 18))))
print(f[['close', 'sma200', 'rsi14', 'pct_from_ath']].tail(3).round(2))"
```

Try a field through the gate:

```bash
.venv/bin/python -m scout_sdk.check plugins/fields/up_days_ratio_20d.py
```

**Experiment:** copy that file and put `.shift(-1)` before `.rolling(20)`, which reads tomorrow's value. The gate must refuse it. Delete the copy afterwards.

## If it fails

| You see | Do this |
|---|---|
| `cannot import name 'Params' from 'scout_sdk'` | `scout_sdk/__init__.py` is still empty |
| `test_no_look_ahead` fails | One of your formulas uses a later day. Compare `fields.py` with the listing |

## Done

```bash
git add . && git commit -m "Step 4: kit"
```
