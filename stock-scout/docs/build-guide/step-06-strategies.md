# Step 6: Strategies, and how they are combined

**Goal:** 13 strategies as separate files, and the engine that combines several into one best-fit list.

**More about it:** `docs/strategies-and-kite-api.html` explains each strategy with a chart; `docs/06-strategies.md`

## Create

The engine. `points` turns a place in a strategy's list into points, `select` adds them up to the fit from 0 to 100, and `explain` tells you when two strategies contradict each other.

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


The strategies. Create the first two, run the test by hand (below), and then add the others one at a time. Each file works without the rest.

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


The tests:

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


## Test this step

```bash test
.venv/bin/python -m pytest -q tests/unit/test_strategies.py
```

Expected: `44 passed`. These tests expect all 13 strategies.

## Test one strategy alone

```bash
.venv/bin/python -m scout_sdk.check plugins/strategies/below_200dma_and_ath.py
```

## Try it by hand

Combine two strategies on invented stocks:

```bash
.venv/bin/python -c "
from tests.helpers import catalogue, cross_section
from tests.samples import demo_frames
from scout.screener.engine import Part, Recipe, select
s = catalogue().strategies
r = Recipe((Part(s['momentum_12_1'], {}), Part(s['low_volatility_trend'], {})), need=1)
print(select(r, cross_section(demo_frames()), min_turnover_cr=0).matched[['fit', 'strategies_matched', 'close']].head(5).round(1))"
```

**Experiment:** write a strategy of your own, for example "RSI below 30". Copy `rsi_pullback.py`, give it a new file name, `id`, `name` and rule, and check it with the gate. Now combine it with another one.

## If it fails

| You see | Do this |
|---|---|
| `KeyError: 'golden_cross'` or similar | That strategy file is missing, or the gate rejected it. Check the file with `scout_sdk.check` |

## Done

```bash
git add . && git commit -m "Step 6: strategies"
```
