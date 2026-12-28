# 06 Strategies as plug-ins

A strategy is one file in `plugins/strategies/`. It receives one row per stock and answers True or False for each. Put a file there, and within about ten seconds the running system offers it on the page, to the agents and to the backtest. No rebuild, no restart. Delete the file, and it is gone.

```text
plugins/          yours: change it at any time
  strategies/     *.py for any rule, *.yaml for criteria without code
  fields/         *.py, new numbers calculated from candles (guide 04)
scout_sdk/        the kit: the only thing that a plug-in imports
scout/            the services: they load plug-ins, and know none of them by name
```

| # | Strategy | Looks for | Order |
|---|---|---|---|
| 1 | Below the 200-day average and the all-time high | Your example | nearest to the high first |
| 2 | Reclaimed the 200-day average | Closed back above it in the last sessions | highest volume first |
| 3 | Golden cross | 50-day average crossed above the 200-day | most recent first |
| 4 | Near the 52-week high on volume | Strength with interest behind it | highest volume first |
| 5 | 20-day channel breakout | Close above the previous 20-day high | strongest month first |
| 6 | Pullback in an uptrend | Low RSI above a rising 200-day average | lowest RSI first |
| 7 | Bullish MACD cross | MACD just crossed its signal line | most recent first |
| 8 | Bollinger squeeze | Unusually narrow bands | narrowest first |
| 9 | 12-1 momentum | Best past year without the last month | strongest first |
| 10 | Volume surge on an up day | Far more volume than normal | highest volume first |
| 11 | Stretched below the 20-day average | Large short-term drop in a long uptrend | most stretched first |
| 12 | Calm uptrend | Low volatility above a rising average | calmest first |
| 13 | Quiet accumulation | Rising volume at a steady price, in an uptrend | highest volume first |

Each strategy is explained with a chart, its exact rule and its typical failure in [strategies-and-kite-api.html](strategies-and-kite-api.html).

## About your example

You asked for stocks that did not cross the 200-day moving average and the all-time high. Two points shaped strategy 1:

- **"Did not cross"** is read as: closed below the average on each of the last 20 sessions. Change `min_sessions_below` for a shorter or longer period.
- **"Below the all-time high" adds nothing on its own.** An average can never exceed the highest price in it, so a close below the 200-day average is always below the all-time high too. The distance does add information, so the strategy asks for a stock between 20% and 60% below its high. Both limits can be changed.

## 1. Add your own

### Without code

The file name becomes the ID, so use lower case and underscores.

**`plugins/strategies/quiet_accumulation.yaml`**

```text
# A strategy without code. The file name is its id.
name: Quiet accumulation
idea: Stocks in a long-term uptrend whose volume picks up while the price barely moves.
risk: Rising volume can also mean that large holders are selling.
keywords: [accumulation, quiet]
rules:
  - { field: close, op: ">", other: sma200 }
  - { field: vol_ratio_20d, op: ">=", value: 1.2 }
  - { field: change_pct, op: between, low: -1, high: 1 }
rank_by: vol_ratio_20d
descending: true
```


The forms of a rule are in guide 07.

### In Python

```python
# plugins/strategies/steady_compounder.py
import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    min_return_pct: float = Field(default=15.0, ge=0, le=500, description="return over the past year")
    max_volatility_pct: float = Field(default=30.0, gt=0, le=200, description="annualised volatility")


@strategy(
    id="steady_compounder",
    name="Steady riser",
    idea="Stocks that rose well over the past year without large swings.",
    risk="A calm past year says little about the next one.",
    params=P,
    rank_by="ret_252d",
    descending=True,
    evidence=("close", "ret_252d", "volatility_63d", "pct_from_52w_high"),
    keywords=("steady", "compounder"),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return (f["ret_252d"] >= p.min_return_pct) & (f["volatility_63d"] <= p.max_volatility_pct)
```

Check it, then watch it appear:

```bash
.venv/bin/python -m scout_sdk.check plugins/strategies/steady_compounder.py
docker compose logs -f screener | grep plugins_loaded
```

As an admin, the **System** button on the page shows the state of every file.

| State | Meaning |
|---|---|
| active | In use |
| rejected | It failed the check. The reason is next to it |
| previous version active | Your last change failed. The version before it still works, until the service restarts |

Useful to know:

- `Params` become a form on the page. Give each setting a default, limits and a description.
- `evidence` lists the fields shown next to each match.
- `keywords` lead questions to the strategy when no language model is used. The model does not need them.
- Files whose name starts with `_` or `.` are ignored, which is handy for drafts.
- Keep `plugins/` in Git. Every run stores a fingerprint of the strategy file, so you can always find the version that produced a result.

**Only install code that you have read.** The check finds mistakes, not bad intentions. An accepted Python file runs inside the screener, with the screener's rights. YAML files contain no code.

## 2. The kit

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


### The gate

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


The services run this check in a separate process without any passwords. A file that crashes or never ends cannot take a service with it.

## 3. The strategies in Python

**`plugins/strategies/below_200dma_and_ath.py`**

```python
import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    min_sessions_below: int = Field(
        default=20,
        ge=1,
        le=1000,
        description="closed below the 200-day average for at least this many sessions in a row",
    )
    min_below_ath_pct: float = Field(
        default=20.0, ge=0, le=99, description="at least this far under the all-time high"
    )
    max_below_ath_pct: float = Field(default=60.0, ge=0, le=100, description="leaves out collapsed stocks")


@strategy(
    id="below_200dma_and_ath",
    name="Below the 200-day average and the all-time high",
    idea=(
        "Stocks that have not closed above their 200-day average for a while and still trade well under "
        "their all-time high."
    ),
    risk=(
        "Most stocks in this list are there for a reason. Cheap against the past is not cheap against the "
        "business."
    ),
    params=P,
    rank_by="pct_from_ath",
    descending=True,
    evidence=("close", "sma200", "pct_from_sma200", "sessions_below_sma200", "ath", "pct_from_ath"),
    keywords=(
        "200",
        "all.?time high",
        r"\bath\b",
        "below",
        "beaten",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    # A close below the 200-day average is always below the all-time high as well, because an
    # average cannot exceed the highest price. The distance from the high is what adds information.
    return (f["sessions_below_sma200"] >= p.min_sessions_below) & f["pct_from_ath"].between(
        -p.max_below_ath_pct, -p.min_below_ath_pct
    )
```


**`plugins/strategies/reclaim_200dma.py`**

```python
import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    within_sessions: int = Field(
        default=5, ge=1, le=60, description="crossed above within this many sessions"
    )
    min_vol_ratio: float = Field(default=1.0, ge=0, le=20, description="volume against its 20-day average")


@strategy(
    id="reclaim_200dma",
    name="Reclaimed the 200-day average",
    idea="Stocks that closed back above their 200-day average within the last few sessions.",
    risk="In a sideways market the price crosses the average again and again, and most crosses fail.",
    params=P,
    rank_by="vol_ratio_20d",
    descending=True,
    evidence=("close", "sma200", "pct_from_sma200", "sessions_above_sma200", "vol_ratio_20d"),
    keywords=(
        "reclaim",
        "back above",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return f["sessions_above_sma200"].between(1, p.within_sessions) & (f["vol_ratio_20d"] >= p.min_vol_ratio)
```


**`plugins/strategies/golden_cross.py`**

```python
import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    within_sessions: int = Field(
        default=20, ge=0, le=120, description="the cross happened within this many sessions"
    )


@strategy(
    id="golden_cross",
    name="Golden cross",
    idea="The 50-day average crossed above the 200-day average recently, and the price holds above both.",
    risk="The averages lag. By the time they cross, much of the move may be over.",
    params=P,
    rank_by="sessions_since_golden_cross",
    descending=False,
    evidence=("close", "sma50", "sma200", "sessions_since_golden_cross", "pct_from_sma50"),
    keywords=("golden cross",),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    recent = f["sessions_since_golden_cross"] <= p.within_sessions
    return recent & (f["sma50"] > f["sma200"]) & (f["close"] > f["sma50"])
```


**`plugins/strategies/breakout_52w_high.py`**

```python
import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    max_below_high_pct: float = Field(
        default=3.0, ge=0, le=30, description="at most this far under the 52-week high"
    )
    min_vol_ratio: float = Field(default=1.5, ge=0, le=20, description="volume against its 20-day average")


@strategy(
    id="breakout_52w_high",
    name="Near the 52-week high on volume",
    idea="Stocks at or close to their highest price of the year, with more volume than usual.",
    risk="False breakouts are common, and buying near a high leaves little room for a stop.",
    params=P,
    rank_by="vol_ratio_20d",
    descending=True,
    evidence=("close", "high_52w", "pct_from_52w_high", "vol_ratio_20d", "ret_21d"),
    keywords=(
        "52.?week high",
        "year(ly)? high",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return (f["pct_from_52w_high"] >= -p.max_below_high_pct) & (f["vol_ratio_20d"] >= p.min_vol_ratio)
```


**`plugins/strategies/donchian_breakout.py`**

```python
import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    max_atr_pct: float = Field(
        default=6.0, gt=0, le=50, description="leaves out stocks that swing more than this per day"
    )


@strategy(
    id="donchian_breakout",
    name="20-day channel breakout",
    idea=(
        "The close is above the highest high of the previous 20 sessions, in a stock that is already "
        "trending up."
    ),
    risk="It wins on a few large trends and loses often in between.",
    params=P,
    rank_by="ret_21d",
    descending=True,
    evidence=("close", "donchian_high_20d", "atr_pct", "pct_from_sma200", "ret_21d"),
    keywords=(
        "donchian",
        "channel",
        "breakout",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return (
        (f["close"] > f["donchian_high_20d"]) & (f["close"] > f["sma200"]) & (f["atr_pct"] <= p.max_atr_pct)
    )
```


**`plugins/strategies/rsi_pullback.py`**

```python
import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    max_rsi: float = Field(default=40.0, gt=0, lt=100, description="RSI at or below this")


@strategy(
    id="rsi_pullback",
    name="Pullback in an uptrend",
    idea="A stock above its rising 200-day average whose RSI has dropped: a dip inside a longer uptrend.",
    risk="Every downtrend starts as a dip in an uptrend.",
    params=P,
    rank_by="rsi14",
    descending=False,
    evidence=("close", "rsi14", "pct_from_sma200", "sma200_slope_20d", "ret_5d"),
    keywords=(
        "dip",
        "pullback",
        "oversold",
        r"\brsi\b",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return (f["rsi14"] <= p.max_rsi) & (f["close"] > f["sma200"]) & (f["sma200_slope_20d"] > 0)
```


**`plugins/strategies/macd_cross.py`**

```python
import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    within_sessions: int = Field(
        default=3, ge=0, le=30, description="the cross happened within this many sessions"
    )


@strategy(
    id="macd_cross",
    name="Bullish MACD cross",
    idea="MACD crossed above its signal line recently, in a stock above its 50-day average.",
    risk="MACD gives many signals, and a large share of them are noise.",
    params=P,
    rank_by="sessions_since_macd_cross",
    descending=False,
    evidence=("close", "macd", "macd_signal", "sessions_since_macd_cross", "pct_from_sma50"),
    keywords=("macd",),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    recent = f["sessions_since_macd_cross"] <= p.within_sessions
    return recent & (f["macd"] > f["macd_signal"]) & (f["close"] > f["sma50"])
```


**`plugins/strategies/bollinger_squeeze.py`**

```python
import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    max_width_rank: float = Field(
        default=10.0,
        gt=0,
        le=100,
        description="band width within the lowest this-many percent of 126 sessions",
    )


@strategy(
    id="bollinger_squeeze",
    name="Bollinger squeeze",
    idea=(
        "The Bollinger bands are narrower than almost any time in the past six months. A quiet stretch "
        "often ends in a large move."
    ),
    risk="The squeeze says nothing about the direction of the move.",
    params=P,
    rank_by="bb_width_rank_126d",
    descending=False,
    evidence=("close", "bb_width", "bb_width_rank_126d", "pct_from_sma50", "atr_pct"),
    keywords=(
        "squeeze",
        "bollinger",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return f["bb_width_rank_126d"] <= p.max_width_rank
```


**`plugins/strategies/momentum_12_1.py`**

```python
import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    top_percent: float = Field(default=20.0, gt=0, le=100, description="keep this share of the universe")
    min_momentum_pct: float = Field(
        default=0.0, ge=-100, le=1000, description="and only if the return is above this"
    )


@strategy(
    id="momentum_12_1",
    name="12-1 momentum",
    idea="The strongest stocks over the past year, ignoring the latest month, which tends to reverse.",
    risk="Momentum is prone to sharp crashes when the market turns.",
    params=P,
    rank_by="mom_12_1",
    descending=True,
    evidence=("close", "mom_12_1", "ret_21d", "ret_252d", "volatility_63d"),
    keywords=(
        "momentum",
        "strongest",
        "winners",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    cutoff = f["mom_12_1"].quantile(1 - p.top_percent / 100)
    return (f["mom_12_1"] >= cutoff) & (f["mom_12_1"] > p.min_momentum_pct)
```


**`plugins/strategies/volume_surge.py`**

```python
import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    min_vol_ratio: float = Field(default=2.5, gt=0, le=50, description="volume against its 20-day average")
    min_change_pct: float = Field(default=2.0, ge=0, le=20, description="rise on the day")


@strategy(
    id="volume_surge",
    name="Volume surge on an up day",
    idea="Volume far above normal on a day the price rose: something changed the market's mind.",
    risk="The surge may be a one-off block deal, or news that is already in the price.",
    params=P,
    rank_by="vol_ratio_20d",
    descending=True,
    evidence=("close", "change_pct", "vol_ratio_20d", "turnover_cr_20d", "pct_from_52w_high"),
    keywords=(
        "(high|unusual|heavy) volume",
        "volume surge",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return (f["vol_ratio_20d"] >= p.min_vol_ratio) & (f["change_pct"] >= p.min_change_pct)
```


**`plugins/strategies/mean_reversion.py`**

```python
import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    max_zscore: float = Field(
        default=-2.0, ge=-10, le=0, description="standard deviations from the 20-day average"
    )


@strategy(
    id="mean_reversion",
    name="Stretched below the 20-day average",
    idea=(
        "The close is unusually far below its 20-day average, in a stock that is still in a long-term "
        "uptrend."
    ),
    risk="A stock can stay stretched, and a real change in the business looks the same at first.",
    params=P,
    rank_by="zscore_20d",
    descending=False,
    evidence=("close", "sma20", "zscore_20d", "rsi14", "pct_from_sma200"),
    keywords=(
        "revert",
        "reversion",
        "stretched",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return (f["zscore_20d"] <= p.max_zscore) & (f["close"] > f["sma200"])
```


**`plugins/strategies/low_volatility_trend.py`**

```python
import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    calmest_percent: float = Field(
        default=30.0, gt=0, le=100, description="keep this share of the universe with the lowest volatility"
    )


@strategy(
    id="low_volatility_trend",
    name="Calm uptrend",
    idea="Stocks in the calmest part of the universe that still trade above a rising 200-day average.",
    risk="These stocks lag badly in strong rallies, and calm periods end without warning.",
    params=P,
    rank_by="volatility_63d",
    descending=False,
    evidence=("close", "volatility_63d", "sma200_slope_20d", "pct_from_sma200", "ret_252d"),
    keywords=(
        "calm",
        r"low.?volatil\w*",
        "stable",
        "defensive",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    calm = f["volatility_63d"] <= f["volatility_63d"].quantile(p.calmest_percent / 100)
    return calm & (f["close"] > f["sma200"]) & (f["sma200_slope_20d"] > 0)
```


The default values are common starting points. Nobody has tuned them for the Indian market. Guide 07 shows how to test them.

## 4. The engine

**`scout/screener/engine.py`**

```python
"""Runs a screen: one strategy or several together, a liquidity floor, extra criteria, then ranking.

With several strategies, each stock gets a FIT from 0 to 100. Every strategy it matches adds points:
half of that strategy's share for matching at all, and up to the other half for being near the top of
the strategy's own ranking. A strategy it does not match adds nothing. So 100 means: first in every
strategy; 50: matched everything but last everywhere, or first in half of them.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from itertools import combinations
from typing import Any

import pandas as pd
from pydantic import ValidationError

from scout.common import rules
from scout.common.contracts import PartResult, Rule, ScreenRequest, ScreenResult, ScreenRow
from scout.common.extra_fields import how_to_fill
from scout_sdk import FIELDS, Params, Strategy

UNKNOWN = "not known"  # stands for an empty sector or size in a choice
TEXTS = ["name", "sector", "size"]  # everything else is a number
MIN_HISTORY = 252  # stocks listed for less than a year lack most of the fields


def frame_from(rows: list[dict[str, Any]], fields: Iterable[str] = FIELDS) -> pd.DataFrame:
    """One row per stock, one column per field. A field without stored values becomes an empty column."""
    names = list(fields)
    f = pd.DataFrame(rows, columns=["symbol", *TEXTS, *names]).set_index("symbol")
    f[TEXTS] = f[TEXTS].astype(object).where(f[TEXTS].notna(), "")
    f[names] = f[names].apply(pd.to_numeric, errors="coerce")
    return f


@dataclass(frozen=True)
class Part:
    strategy: Strategy
    params: dict[str, Any]
    weight: float = 1.0


@dataclass(frozen=True)
class Recipe:
    """Everything that decides which stocks are selected."""

    parts: tuple[Part, ...]
    extra: tuple[Rule, ...] = ()
    need: int = 1  # how many of the parts a stock must match
    sectors: tuple[str, ...] = ()  # only these; empty for all
    sizes: tuple[str, ...] = ()
    per_sector: int | None = None  # the most stocks from one sector
    id: str = ""  # set if the recipe was saved under a name
    name: str = ""

    @property
    def combined(self) -> bool:
        return len(self.parts) > 1

    @property
    def label(self) -> str:
        return self.name or " + ".join(p.strategy.name for p in self.parts)

    @property
    def key(self) -> str:
        return self.id or "+".join(p.strategy.id for p in self.parts)

    @property
    def version(self) -> str:
        return "+".join(p.strategy.version for p in self.parts)


@dataclass(frozen=True)
class Selection:
    matched: (
        pd.DataFrame
    )  # every match, ranked; with several strategies also the columns fit and strategies_matched
    universe: pd.DataFrame  # every stock that was eligible
    masks: pd.DataFrame  # one True/False column per part
    params: list[Params]
    rank_by: str
    descending: bool


def settings(s: Strategy, params: dict[str, Any]) -> Params:
    try:
        return s.params(**params)
    except ValidationError as exc:
        first = exc.errors()[0]
        raise rules.RuleError(
            f"{s.name}, setting {'.'.join(map(str, first['loc']))}: {first['msg']}"
        ) from None


def points(s: Strategy, f: pd.DataFrame, mask: pd.Series) -> pd.Series:
    """1 for the best match of this strategy, 0.5 for the last, 0 for no match. Equal values share a rank."""
    values = f.loc[mask, s.rank_by]
    place = values.rank(ascending=not s.descending, method="average", na_option="bottom")
    share = 1 - (place - 1) / (len(values) - 1) if len(values) > 1 else place * 0 + 1
    return (0.5 + 0.5 * share).reindex(f.index, fill_value=0.0)


def fields_used(r: Recipe, rank_by: str | None = None) -> set[str]:
    used = {*rules.names_in(list(r.extra)), *([rank_by] if rank_by else [])}
    return used | {n for p in r.parts for n in (p.strategy.rank_by, *p.strategy.evidence)}


def select(
    r: Recipe,
    f: pd.DataFrame,
    *,
    min_turnover_cr: float,
    rank_by: str | None = None,
    descending: bool | None = None,
) -> Selection:
    ids = [p.strategy.id for p in r.parts]
    if len(set(ids)) != len(ids):
        raise rules.RuleError("the same strategy is listed twice")
    if r.need > len(r.parts):
        raise rules.RuleError(f"{r.need} strategies must match, but only {len(r.parts)} are given")
    params = [settings(p.strategy, p.params) for p in r.parts]
    known, extra = f.columns.drop(TEXTS, errors="ignore"), list(r.extra)
    rules.check(extra, known)
    if rank_by and rank_by not in known:
        raise rules.RuleError(f"unknown field: {rank_by}")
    # A field of today or from a plug-in can be empty for all stocks. Say how to fill it, because "no
    # stock matched" would be misleading.
    used = fields_used(r, rank_by)
    if missing := sorted(used - set(f.columns)):
        raise rules.RuleError(f"unknown field: {', '.join(missing)}")
    if empty := sorted(n for n in used - FIELDS.keys() if f[n].isna().all() and len(f)):
        raise rules.RuleError(f"no values yet for {', '.join(empty)}: {how_to_fill(empty[0])}")
    # Liquidity and history come first, so that percentile-based strategies rank eligible stocks only.
    eligible = f[(f["turnover_cr_20d"] >= min_turnover_cr) & (f["history_sessions"] >= MIN_HISTORY)]
    allowed = rules.match_all(extra, eligible)
    for column, wanted, script in (
        ("sector", r.sectors, "scripts/sync.sh"), ("size", r.sizes, "scripts/download.sh sizes")
    ):  # fmt: skip
        if wanted:
            if column not in f or not f[column].astype(bool).any():
                raise rules.RuleError(f"the {column} of your stocks is not known yet: run {script}")
            allowed &= eligible[column].replace("", UNKNOWN).isin(wanted)
    masks = pd.DataFrame(
        {
            p.strategy.id: p.strategy.screen(eligible, q).fillna(False).astype(bool) & allowed
            for p, q in zip(r.parts, params, strict=True)
        },
        index=eligible.index,
    )
    matched = eligible[masks.sum(axis=1) >= r.need]
    first = r.parts[0].strategy
    if r.combined:
        total = sum(p.weight for p in r.parts)
        fit = pd.Series(0.0, index=eligible.index)
        for p in r.parts:
            fit += points(p.strategy, eligible, masks[p.strategy.id]) * p.weight / total * 100
        matched = matched.assign(
            fit=fit.loc[matched.index], strategies_matched=masks.sum(axis=1).loc[matched.index].astype(float)
        )
    column = rank_by or ("fit" if r.combined else first.rank_by)
    if descending is not None:
        down = descending
    else:  # a field chosen by the user keeps the strategy's direction only if it is the strategy's own field
        down = True if column == "fit" else first.descending
    # The symbol breaks ties, so the same data always gives the same order.
    ranked = matched.sort_index().sort_values(column, ascending=not down, kind="stable", na_position="last")
    return Selection(ranked, eligible, masks, params, column, down)


def spread_out(ranked: pd.DataFrame, per_sector: int | None) -> pd.DataFrame:
    """Keeps the best few of each sector. Stocks whose sector is not known are never left out for it."""
    if per_sector is None or "sector" not in ranked:
        return ranked
    place = ranked.groupby("sector").cumcount()
    return ranked[(place < per_sector) | (ranked["sector"] == "")]


def explain(r: Recipe, sel: Selection) -> list[str]:
    """Why a combination finds little: strategies that contradict each other are easy to miss."""
    notes = []
    for a, b in combinations(r.parts, 2):
        x, y = sel.masks[a.strategy.id], sel.masks[b.strategy.id]
        if x.any() and y.any() and not (x & y).any():
            notes.append(f"No stock matches both “{a.strategy.name}” and “{b.strategy.name}” today.")
    notes += [
        f"“{p.strategy.name}” matches nothing today." for p in r.parts if not sel.masks[p.strategy.id].any()
    ]
    return notes


def run(r: Recipe, f: pd.DataFrame, req: ScreenRequest, *, as_of: date, stale: bool = False) -> ScreenResult:
    sel = select(r, f, min_turnover_cr=req.min_turnover_cr, rank_by=req.rank_by, descending=req.descending)
    if r.combined:  # the ranking field of each strategy; all evidence of all strategies would be too wide
        shown = ["fit", "strategies_matched", "close", *(p.strategy.rank_by for p in r.parts)]
    else:
        shown = list(r.parts[0].strategy.evidence)
    columns = list(dict.fromkeys([*shown, *rules.names_in(list(r.extra)), sel.rank_by, "turnover_cr_20d"]))
    kept = spread_out(sel.matched, r.per_sector)
    notes = explain(r, sel) if r.combined else []
    if left_out := len(sel.matched) - len(kept):
        notes.append(f"{left_out} more matched, but you asked for at most {r.per_sector} from one sector.")
    rows = [
        ScreenRow(
            rank=i,
            symbol=str(symbol),
            name=str(row["name"]),
            sector=str(row.get("sector", "")),
            size=str(row.get("size", "")),
            metrics={c: None if pd.isna(row[c]) else round(float(row[c]), 2) for c in columns},
            matched_by=[p.strategy.id for p in r.parts if sel.masks.at[symbol, p.strategy.id]],
        )
        for i, (symbol, row) in enumerate(kept.head(req.limit).iterrows(), 1)
    ]
    parts = [
        PartResult(
            strategy_id=p.strategy.id,
            name=p.strategy.name,
            version=p.strategy.version,
            risk=p.strategy.risk,
            params=q.model_dump(),
            weight=p.weight,
            matched=int(sel.masks[p.strategy.id].sum()),
        )
        for p, q in zip(r.parts, sel.params, strict=True)
    ]
    return ScreenResult(
        run_id=str(uuid.uuid4()),
        strategy_id=r.key,
        strategy_name=r.label,
        strategy_version=r.version,
        as_of=as_of,
        stale=stale,
        params={} if r.combined else sel.params[0].model_dump(),
        parts=parts,
        need=r.need,
        notes=notes,
        rank_by=sel.rank_by,
        descending=sel.descending,
        universe_size=len(sel.universe),
        matched=len(sel.matched),
        rows=rows,
    )
```


Two rules apply to every strategy. A stock needs 252 sessions of history, and an average traded value of at least ₹5 crore a day. The second one can be changed in each request. It keeps out stocks that look attractive only because almost nobody trades them.

## Checkpoint

**`tests/helpers.py`**

```python
from functools import lru_cache

import pandas as pd

from scout.common.plugins import Catalogue, PluginHost
from scout.screener.engine import Part, Recipe, run, select


@lru_cache
def catalogue() -> Catalogue:
    """The real plug-ins folder, loaded through the real gate."""
    host = PluginHost("plugins")
    host.refresh()
    return host.current


def cross_section(features: dict[str, pd.DataFrame], back: int = 0) -> pd.DataFrame:
    """One row per stock, as the screener sees it, `back` sessions before the last."""
    f = pd.DataFrame({s: x.iloc[-1 - back] for s, x in features.items()}).T.astype(float)
    f.insert(0, "name", f.index)
    return f


def pick(strategy, frame, *, params=None, extra=(), min_turnover_cr=0.0, **kw):
    """Runs one strategy alone."""
    recipe = Recipe((Part(strategy, params or {}),), tuple(extra))
    return select(recipe, frame, min_turnover_cr=min_turnover_cr, **kw)


def run_one(strategy, frame, req, **kw):
    return run(Recipe((Part(strategy, req.params),), tuple(req.extra_rules)), frame, req, **kw)
```


**`tests/unit/test_strategies.py`**

```python
from datetime import date

import pytest

from scout.common.contracts import CustomStrategy, ScreenRequest
from scout.common.rules import RuleError, as_strategy
from scout.screener.engine import Part, Recipe, run, select
from tests.helpers import catalogue, cross_section, pick, run_one
from tests.samples import demo_frames

ALL = catalogue().strategies
FEATURES = demo_frames()
TODAY = cross_section(FEATURES)


def picks(sid, frame=TODAY, **params):
    return pick(ALL[sid], frame, params=params).matched


def test_all_plugins_are_active():
    assert [s.file for s in catalogue().status if s.state != "active"] == []
    assert len(ALL) >= 13


@pytest.mark.parametrize("sid", ALL)
def test_each_strategy_finds_something_but_not_everything(sid):
    found = [len(picks(sid, cross_section(FEATURES, back))) for back in range(0, 600, 25)]
    assert sum(found) > 0, "never matched anything in two years of data"
    assert sum(found) < 0.5 * len(found) * len(TODAY), "matches too much to be a filter"


@pytest.mark.parametrize("sid", ALL)
def test_default_parameters_are_valid_and_described(sid):
    schema = ALL[sid].params.model_json_schema()
    ALL[sid].params()
    assert all("default" in p and "description" in p for p in schema["properties"].values())


# Strategy 1 is the one from the original request, so its rule is checked independently.
def test_below_200dma_and_ath_against_a_plain_loop():
    expected = {
        s for s, r in TODAY.iterrows() if r["sessions_below_sma200"] >= 20 and -60 <= r["pct_from_ath"] <= -20
    }
    got = picks("below_200dma_and_ath")
    assert expected and set(got.index) == expected
    assert (got["close"] < got["sma200"]).all() and (got["close"] < got["ath"]).all()
    assert got["pct_from_ath"].is_monotonic_decreasing  # nearest to the high comes first


def test_parameters_change_the_result():
    assert len(picks("rsi_pullback", max_rsi=60)) > len(picks("rsi_pullback", max_rsi=30))


@pytest.mark.parametrize("params", [{"max_rsi": 500}, {"max_rsi": "abc"}, {"unknown": 1}])
def test_bad_parameters_are_rejected(params):
    with pytest.raises(RuleError):
        picks("rsi_pullback", **params)


def test_extra_rules_ranking_limit_and_evidence():
    req = ScreenRequest(
        strategy_id="momentum_12_1", params={"top_percent": 100}, min_turnover_cr=0, limit=3,
        rank_by="rsi14", descending=False, extra_rules=[{"field": "rsi14", "op": "<", "value": 60}],
    )  # fmt: skip
    r = run_one(ALL["momentum_12_1"], TODAY, req, as_of=date(2026, 12, 18))
    rsi = [row.metrics["rsi14"] for row in r.rows]
    assert len(rsi) == 3 and rsi == sorted(rsi) and max(rsi) < 60
    assert r.matched >= 3 and [row.rank for row in r.rows] == [1, 2, 3]


def test_liquidity_floor_applies_before_percentile_ranking():
    s = pick(ALL["momentum_12_1"], TODAY, min_turnover_cr=TODAY["turnover_cr_20d"].median())
    assert len(s.universe) == pytest.approx(len(TODAY) / 2, abs=1)
    assert len(s.matched) <= 0.2 * len(s.universe) + 1


def test_custom_strategy_behaves_like_a_built_in():
    c = CustomStrategy(
        name="My mix", rules=[{"field": "close", "op": ">", "other": "sma50", "multiplier": 1.02}]
    )
    got = pick(as_strategy("custom_my_mix", c, "v1"), TODAY).matched
    assert len(got) and (got["close"] > got["sma50"] * 1.02).all()


# ---------- several strategies together ----------
A, B = "momentum_12_1", "low_volatility_trend"


def combine(*parts, need=1, **kw):
    recipe = Recipe(tuple(Part(ALL[i], {}, w) for i, w in parts), need=need)
    return recipe, select(recipe, TODAY, min_turnover_cr=0, **kw)


def test_need_decides_between_any_and_all():
    a, b = set(picks(A).index), set(picks(B).index)
    assert set(combine((A, 1), (B, 1))[1].matched.index) == a | b
    assert set(combine((A, 1), (B, 1), need=2)[1].matched.index) == a & b


def test_fit_by_hand():
    """Best of 3 in one strategy and last of 2 in the other, equal weights: (1 + 0.5) / 2 = 75."""
    f = TODAY.iloc[:4].copy()
    f["mom_12_1"], f["volatility_63d"] = [30.0, 20.0, 10.0, 1.0], [9.0, 5.0, 99.0, 99.0]
    f["close"], f["sma200"], f["sma200_slope_20d"] = 100.0, 90.0, 1.0
    parts = (Part(ALL[A], {"top_percent": 75}), Part(ALL[B], {"calmest_percent": 50}))
    got = select(Recipe(parts), f, min_turnover_cr=0).matched["fit"]
    # momentum order: 0, 1, 2 -> 1, .75, .5; calm order: 1, 0 -> 1, .5
    assert list(got.round(1)) == [87.5, 75.0, 25.0] and list(got.index) == [
        f.index[1],
        f.index[0],
        f.index[2],
    ]
    heavy = (Part(ALL[A], {"top_percent": 75}, 3), Part(ALL[B], {"calmest_percent": 50}, 1))
    got = select(Recipe(heavy), f, min_turnover_cr=0).matched["fit"]
    assert got[f.index[0]] == pytest.approx((1 * 3 + 0.5 * 1) / 4 * 100)


def test_fit_is_between_0_and_100_and_sorts_the_result():
    _, sel = combine(*((i, 1) for i in list(ALL)[:8]))
    fit = sel.matched["fit"]
    assert fit.is_monotonic_decreasing and 0 < fit.min() and fit.max() <= 100


def test_matching_more_strategies_is_reported_per_stock():
    recipe, _ = combine((A, 1), (B, 1))
    r = run(
        recipe, TODAY, ScreenRequest(strategy_id=A, min_turnover_cr=0, limit=200), as_of=date(2026, 12, 18)
    )
    a, b = set(picks(A).index), set(picks(B).index)
    for row in r.rows:
        assert set(row.matched_by) == {i for i, s in ((A, a), (B, b)) if row.symbol in s}
        assert row.metrics["strategies_matched"] == len(row.matched_by)
    assert [p.matched for p in r.parts] == [len(a), len(b)]


def test_contradicting_strategies_are_pointed_out():
    """One wants the price below the 200-day average, the other above it."""
    recipe, sel = combine(("below_200dma_and_ath", 1), (B, 1), need=2)
    r = run(recipe, TODAY, ScreenRequest(strategy_id="x", min_turnover_cr=0), as_of=date(2026, 12, 18))
    assert r.matched == 0 and "No stock matches both" in r.notes[0]


def test_impossible_combinations_are_refused():
    with pytest.raises(RuleError, match="twice"):
        combine((A, 1), (A, 1))
    with pytest.raises(RuleError, match="only 2"):
        combine((A, 1), (B, 1), need=3)


def classified():
    f = TODAY.copy()
    f["sector"] = ["Power" if i % 2 else "IT" for i in range(len(f))]
    f["size"] = ["Large" if i < 20 else "" for i in range(len(f))]
    return f


def test_sector_size_and_the_most_from_one_sector():
    f, part = classified(), (Part(ALL["momentum_12_1"], {"top_percent": 50.0}),)
    everything = select(Recipe(part), f, min_turnover_cr=0).matched
    power = select(Recipe(part, sectors=("Power",)), f, min_turnover_cr=0).matched
    large = select(Recipe(part, sizes=("Large",)), f, min_turnover_cr=0).matched
    # The strategy still ranks all stocks: the choice removes some of its matches, and adds none.
    assert list(power.index) == [s for s in everything.index if f.at[s, "sector"] == "Power"]
    assert set(large.index) == {s for s in everything.index if f.at[s, "size"] == "Large"}
    req = ScreenRequest(strategy_id="x", min_turnover_cr=0, limit=200)
    r = run(Recipe(part, per_sector=2), f, req, as_of=date(2026, 12, 18))
    assert sorted(x.sector for x in r.rows) == ["IT", "IT", "Power", "Power"] and r.matched == len(everything)
    assert "at most 2 from one sector" in r.notes[0] and r.rows[0].symbol == everything.index[0]


def test_a_choice_that_cannot_work_is_explained():
    f = classified().assign(sector="")
    with pytest.raises(RuleError, match=r"sector of your stocks is not known yet: run scripts/sync\.sh"):
        select(Recipe((Part(ALL["golden_cross"], {}),), sectors=("IT",)), f, min_turnover_cr=0)


def test_stocks_without_a_known_sector_can_be_chosen_too():
    f = classified()
    f.loc[f.index[::3], "sector"] = ""
    part = (Part(ALL["momentum_12_1"], {"top_percent": 50.0}),)
    got = select(Recipe(part, sectors=("not known",)), f, min_turnover_cr=0).matched
    assert len(got) and set(f.loc[got.index, "sector"]) == {""}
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


```bash
.venv/bin/python -m pytest -q tests/unit/test_strategies.py tests/unit/test_plugins.py
```

The first file tests every plug-in in the folder, including the ones that you add.
