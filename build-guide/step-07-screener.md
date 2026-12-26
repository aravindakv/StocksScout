# Step 7: The screener service and the backtest

**Goal:** strategies over HTTP, saved combinations, an honest test on the past, and suggestions with reasons.

**More about it:** `docs/07-criteria-and-backtests.md`, `docs/17-suggestions.md`

## Create

**`scout/screener/backtest.py`**

```python
"""Did the picks do better than the universe they were picked from?

Once a month the screen runs on what was known that day: the last stored week end of the month.
Its top picks are held with equal weight for one month and compared with the equal-weight average
of all eligible stocks.
"""

import math
from datetime import date
from typing import Any

import pandas as pd

from scout.common.contracts import BacktestRequest
from scout.screener.engine import Recipe, select

CAVEATS = [
    "Survivorship bias: the test uses today's universe, so stocks that failed or left the index are missing. "
    "Real results would usually have been worse.",
    "It assumes trades at the closing price that produced the signal, and leaves out taxes.",
    "Trying many parameters and keeping the best one overstates what to expect. Hold back a period to check.",
]


def backtest(r: Recipe, frames: list[tuple[date, pd.DataFrame]], req: BacktestRequest) -> dict[str, Any]:
    periods: list[dict[str, Any]] = []
    previous: set[str] = set()
    for (day, now), (_, later) in zip(frames, frames[1:], strict=False):
        sel = select(r, now, min_turnover_cr=req.min_turnover_cr)
        held = [x for x in sel.matched.index[: req.limit] if x in later.index]
        eligible = sel.universe.index.intersection(later.index)
        if eligible.empty:
            continue
        returns = (later.loc[eligible, "close"] / now.loc[eligible, "close"] - 1) * 100
        benchmark = float(returns.mean())
        if not held:
            previous = set()
            periods.append(
                {"date": day, "picks": 0, "picks_return": None, "universe_return": round(benchmark, 2)}
            )
            continue
        # Share of the portfolio that was replaced; each replacement is one sale and one purchase.
        turnover = len(set(held) - previous) / len(held)
        cost = turnover * 2 * req.cost_pct_per_trade_side
        previous = set(held)
        periods.append(
            {
                "date": day,
                "picks": len(held),
                "universe_return": round(benchmark, 2),
                "picks_return": round(float(returns.loc[held].mean()) - cost, 2),
            }  # fmt: skip
        )
    excess = pd.Series([p["picks_return"] - p["universe_return"] for p in periods if p["picks"]], dtype=float)
    n = len(excess)
    spread = float(excess.std(ddof=1)) if n > 1 else 0.0
    t = round(float(excess.mean()) / (spread / math.sqrt(n)), 2) if spread > 0 else None
    return {
        "strategy_id": r.key,
        "strategy_name": r.label,
        "strategy_version": r.version,
        "months": len(periods),
        "months_with_picks": n,
        "average_monthly_excess_pct": round(float(excess.mean()), 2) if n else None,
        "months_ahead_pct": round(float((excess > 0).mean()) * 100, 1) if n else None,
        "t_statistic": t,
        "reading": reading(n, t),
        "caveats": CAVEATS,
        "periods": periods,
    }


def reading(n: int, t: float | None) -> str:
    if n < 24 or t is None:
        return "Too few months with picks to conclude anything."
    if t >= 3:
        return "The picks beat the universe by more than luck easily explains. The caveats still apply."
    if t <= -3:
        return "The picks did worse than the universe by more than luck easily explains."
    return "The difference is small enough to be luck. Treat the strategy as unproven."
```


The second test looks at stocks that you choose:

**`scout/screener/stock_test.py`**

```python
"""How did a strategy work on the stocks that you chose?

The other backtest asks whether a strategy picks better stocks than the average. This one asks about
timing: after the month ends on which this stock matched, did it do better than it usually does? So
the stock is compared with itself, and a stock that simply rose for years earns no praise for that.

One stock gives few occasions, and few occasions prove little. The test therefore counts how many
separate ones there were, and how often the same pattern of purchases, moved to other months, would
have done as well. If that happens often, the result is luck until proven otherwise.
"""

from collections.abc import Sequence
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from scout.common.contracts import StockTestRequest
from scout.common.rules import RuleError
from scout.screener.engine import Recipe, select

HORIZONS = (1, 3, 6)  # months after the signal
MAIN = 3  # the verdict looks at this one only: choosing the best of three afterwards would be cheating
ENOUGH = 10  # separate occasions
LUCK_PCT = 5.0
CAVEATS = [
    "Only month ends are looked at. A signal that came and went within a month is not seen.",
    "You choose the stock today, knowing that it survived. Companies that failed are not in your list.",
    "It assumes trades at the closing price that produced the signal. Dividends and taxes are left out.",
    "The more strategies and stocks you try, the more likely it is that one looks good by luck. About one "
    "test in twenty does.",
]


def separate(months: Sequence[int], gap: int) -> int:
    """Matches in neighbouring months share most of their future, so they are one occasion, not several."""
    count, free_from = 0, -1
    for m in sorted(set(months)):
        if m >= free_from:
            count, free_from = count + 1, m + gap
    return count


def luck(series: list[tuple[np.ndarray, np.ndarray]]) -> float | None:
    """`series` has one pair for each stock: what followed each month, and whether it matched there.
    Moves the pattern of matches through time, for all stocks together, and returns in how many percent
    of all positions the difference was at least as large, up or down. The pattern stays whole, so
    matches that come in clusters stay in clusters."""
    longest = max((len(after) for after, _ in series), default=0)

    def edge(shift: int) -> float:
        gains = [(after - after.mean())[np.roll(hit, shift)] for after, hit in series]
        return float(np.concatenate(gains).mean())

    if longest < 2 or not any(hit.any() for _, hit in series):
        return None
    edges = np.array([edge(s) for s in range(longest)])
    if np.allclose(edges, edges[0]):
        return None  # it matched always, so there is nothing to compare
    return round(float((np.abs(edges) >= abs(edges[0]) - 1e-9).mean()) * 100, 1)


def worst_fall(values: list[float]) -> float:
    v = np.array(values)
    return round(float((v / np.maximum.accumulate(v) - 1).min()) * 100, 1)


def follow(close: np.ndarray, hit: np.ndarray, cost: float) -> dict[str, Any]:
    """₹1 that is in the stock only while it matches, and ₹1 that stays in it. Decided once a month."""
    rule, hold, inside = [1.0], [1.0 - cost], False
    for i in range(len(close) - 1):
        change = close[i + 1] / close[i]
        value = rule[-1]
        if bool(hit[i]) != inside:
            value, inside = value * (1 - cost), bool(hit[i])
        rule.append(value * (change if inside else 1))
        hold.append(hold[-1] * change)
    if inside:
        rule[-1] *= 1 - cost
    hold[-1] *= 1 - cost
    return {
        "months_invested": int(hit[:-1].sum()),
        "rule_total_pct": round((rule[-1] - 1) * 100, 1),
        "hold_total_pct": round((hold[-1] - 1) * 100, 1),
        "rule_worst_fall_pct": worst_fall(rule),
        "hold_worst_fall_pct": worst_fall(hold),
    }


def stock_test(r: Recipe, frames: list[tuple[date, pd.DataFrame]], req: StockTestRequest) -> dict[str, Any]:
    wanted, days = list(dict.fromkeys(req.symbols)), [d for d, _ in frames]
    selections = [select(r, f, min_turnover_cr=req.min_turnover_cr) for _, f in frames]
    # One column per stock, one row per month end.
    close = pd.DataFrame([f["close"].reindex(wanted) for _, f in frames], index=range(len(frames)))
    eligible = pd.DataFrame([[s in x.universe.index for s in wanted] for x in selections], columns=wanted)
    hit = pd.DataFrame([[s in x.matched.index for s in wanted] for x in selections], columns=wanted)
    names = {s: str(f.at[s, "name"]) for _, f in frames for s in wanted if s in f.index}

    skipped = [
        {
            "symbol": s,
            "reason": "less than a year of prices, or too little traded all the time"
            if s in names
            else "not in your stock list",
        }
        for s in wanted
        if eligible[s].sum() < MAIN + 2
    ]
    tested = [s for s in wanted if s not in {x["symbol"] for x in skipped}]
    if not tested:
        raise RuleError("; ".join(f"{x['symbol']}: {x['reason']}" for x in skipped))

    trade = 2 * req.cost_pct_per_trade_side  # one purchase and one sale
    after = {h: (close.shift(-h) / close - 1) * 100 - trade for h in HORIZONS}
    market = {h: average_stock(selections, frames, h) - trade for h in HORIZONS}
    horizons = []
    for h in HORIZONS:
        series, months, others = [], [], []
        for s in tested:
            known = eligible[s] & after[h][s].notna()
            series.append((after[h].loc[known, s].to_numpy(), hit.loc[known, s].to_numpy()))
            mine = [m for m in after[h].index[known] if hit.at[m, s]]
            months += mine
            others += [market[h][m] for m in mine]
        gains = np.concatenate([a[x] for a, x in series])
        n = len(gains)
        # What the same stocks did on average: each stock counts as often as it matched.
        usual = np.concatenate([np.full(int(x.sum()), a.mean()) for a, x in series if len(a)])
        horizons.append(
            {
                "months": h,
                "matches": n,
                "separate": separate(months, h),
                "average_pct": round(float(gains.mean()), 2) if n else None,
                "usual_pct": round(float(usual.mean()), 2) if n else None,
                "market_pct": round(float(np.mean(others)), 2) if n else None,
                "gained_pct": round(float((gains > 0).mean()) * 100) if n else None,
                "luck_pct": luck(series),
            }
        )

    stocks, occasions = [], []
    for s in tested:
        there = close[s].notna()
        first = int(eligible[s].idxmax())  # before that, the strategy could not judge it
        span = there & (there.index >= first)
        known = eligible[s] & after[MAIN][s].notna()
        chosen = known & hit[s]
        stocks.append(
            {
                "symbol": s,
                "name": names[s],
                "months_tested": int(eligible[s].sum()),
                "matches": int((hit[s] & eligible[s]).sum()),
                "average_pct": mean(after[MAIN].loc[chosen, s]),
                "usual_pct": mean(after[MAIN].loc[known, s]),
                **follow(
                    close.loc[span, s].to_numpy(),
                    hit.loc[span, s].to_numpy(),
                    req.cost_pct_per_trade_side / 100,
                ),
            }
        )
        occasions += [
            {
                "symbol": s,
                "date": days[m],
                "price": round(float(close.at[m, s]), 2),
                "after": {str(h): number(after[h].at[m, s]) for h in HORIZONS},
            }
            for m in hit.index[hit[s]]
        ]
    main = next(x for x in horizons if x["months"] == MAIN)
    return {
        "strategy_id": r.key,
        "strategy_name": r.label,
        "strategy_version": r.version,
        "first": days[0],
        "last": days[-1],
        "main_months": MAIN,
        "reading": reading(main),
        "horizons": horizons,
        "stocks": stocks,
        "occasions": sorted(occasions, key=lambda o: (o["date"], o["symbol"]), reverse=True),
        "prices": [
            {"date": days[m], "close": round(float(p), 2), "matched": bool(hit.at[m, tested[0]])}
            for m, p in close[tested[0]].dropna().items()
        ]
        if len(tested) == 1
        else [],
        "not_tested": skipped,
        "cost_pct": trade,
        "caveats": CAVEATS,
    }


def average_stock(selections: list[Any], frames: list[tuple[date, pd.DataFrame]], h: int) -> pd.Series:
    """What the average eligible stock did in the `h` months after each month end, in percent."""
    out = {}
    for m in range(len(frames)):
        if m + h < len(frames):
            now, later = selections[m].universe["close"], frames[m + h][1]["close"]
            both = now.index.intersection(later.index)
            out[m] = float((later[both] / now[both] - 1).mean() * 100) if len(both) else np.nan
        else:
            out[m] = np.nan
    return pd.Series(out)


def number(v: float) -> float | None:
    return None if pd.isna(v) else round(float(v), 2)


def mean(v: pd.Series) -> float | None:
    return number(v.mean()) if len(v) else None


def reading(m: dict[str, Any]) -> str:
    if not m["matches"]:
        return "It never matched at a month end that is long enough ago, so there is nothing to judge."
    if m["luck_pct"] is None:
        return "It matched every time, so there are no other months to compare with."
    if m["separate"] < ENOUGH:
        times = "one occasion" if m["separate"] == 1 else f"{m['separate']} separate occasions"
        return f"Only {times}. That is too few to conclude anything, however good or bad the averages look."
    if m["luck_pct"] > LUCK_PCT:
        return "The difference from other months is small enough to be luck. Treat the strategy as unproven here."
    better = m["average_pct"] > m["usual_pct"]
    return (
        f"After these signals it did {'better' if better else 'worse'} than usual, and luck explains that less "
        "easily. This is a hint, not a proof: about one test in twenty looks like this by luck alone."
    )
```


Live prices and accounts are joined to the stored figures here:

**`scout/screener/today.py`**

```python
"""Joins live prices and company accounts to the stored figures of each stock."""

from typing import Any

import numpy as np
import pandas as pd

from scout.common.extra_fields import TODAY_FIELDS


def join(f: pd.DataFrame, body: dict[str, Any]) -> pd.DataFrame:
    """A copy of the frame with a column for every field of today. What is not known stays empty."""
    quotes = pd.DataFrame(body["quotes"], columns=["symbol", "price", "previous_close", "open"])
    quotes = quotes.set_index("symbol").astype(float).reindex(f.index)
    figures = pd.DataFrame({a["symbol"]: a["data"] for a in body["accounts"]}).T.reindex(f.index)
    price = quotes["price"]
    live = {
        "live_price": price,
        "live_change_pct": (price / quotes["previous_close"] - 1) * 100,
        "live_from_open_pct": (price / quotes["open"] - 1) * 100,
        "live_pct_from_sma200": (price / f["sma200"] - 1) * 100,
        "live_pct_from_52w_high": (price / f["high_52w"] - 1) * 100,
    }
    extra = pd.DataFrame(index=f.index)
    for name in TODAY_FIELDS:
        extra[name] = live[name] if name in live else figures.get(name, np.nan)
    return pd.concat([f, extra.astype(float)], axis=1)
```


The rules behind the suggestions are data. The code only counts what speaks for and against:

**`plugins/advice.yaml`**

```text
# The rules behind "Consider buying", "Wait", "Avoid" and "Consider selling".
#
# Each check speaks for a stock, against it, or not at all. The score is the weighted balance, from
# -100 (everything against) to 100 (everything for). Checks without data do not count.
# Change numbers, remove checks or add some: the next suggestion uses the new file.
# These are common starting values, not proven ones. "Check these rules on the past" on the page
# tests the price checks. Company accounts cannot be tested, because they have no history here.
consider_buying_from: 40
avoid_below: -20

checks:
  # ---------- price ----------
  - name: Trend
    weight: 2
    for: [{ field: close, op: ">", other: sma200 }, { field: sma200_slope_20d, op: ">", value: 0 }]
    against: [{ field: close, op: "<", other: sma200 }]
    good: The price is above a rising 200-day average
    bad: The price is below its 200-day average
  - name: Strength over a year
    weight: 2
    for: [{ field: mom_12_1, op: ">", value: 10 }]
    against: [{ field: mom_12_1, op: "<", value: -10 }]
    good: It rose by more than 10% over the past year, without the latest month
    bad: It fell by more than 10% over the past year, without the latest month
  - name: Distance from the 50-day average
    weight: 1
    for: [{ field: pct_from_sma50, op: between, low: -5, high: 10 }]
    against: [{ field: pct_from_sma50, op: ">", value: 20 }]
    good: The price is close to its 50-day average
    bad: The price is more than 20% above its 50-day average, so a setback is likely to hurt
  - name: Swings
    weight: 1
    for: [{ field: volatility_63d, op: "<", value: 30 }]
    against: [{ field: volatility_63d, op: ">", value: 50 }]
    good: It swings less than most stocks
    bad: It swings very widely
  - name: Traded value
    weight: 1
    for: [{ field: turnover_cr_20d, op: ">=", value: 20 }]
    against: [{ field: turnover_cr_20d, op: "<", value: 5 }]
    good: More than ₹20 crore is traded on an average day
    bad: Little is traded, so selling quickly may cost you
  # ---------- today ----------
  - name: Today's move
    weight: 2
    against: [{ field: live_change_pct, op: "<", value: -5 }]
    bad: It is down by more than 5% today. Find out why first
  # ---------- company accounts ----------
  - name: Return on capital
    weight: 2
    for: [{ field: acc_roce_pct, op: ">", value: 15 }]
    against: [{ field: acc_roce_pct, op: "<", value: 8 }]
    good: It earns more than 15% on the capital it uses
    bad: It earns less than 8% on the capital it uses
  - name: Profit growth
    weight: 2
    for: [{ field: acc_profit_growth_3y_pct, op: ">", value: 10 }]
    against: [{ field: acc_profit_growth_3y_pct, op: "<", value: 0 }]
    good: Profit grew by more than 10% a year over three years
    bad: Profit is lower than three years ago
  - name: Debt
    weight: 1
    for: [{ field: acc_debt_to_equity, op: "<", value: 0.5 }]
    against: [{ field: acc_debt_to_equity, op: ">", value: 1.5 }]
    good: It has little debt
    bad: It has a lot of debt (normal for banks and lenders, not for others)
  - name: Price against profit
    weight: 1
    for: [{ field: acc_pe, op: between, low: 0, high: 25 }]
    against: [{ field: acc_pe, op: ">", value: 60 }]
    good: You pay less than 25 years of today's profit
    bad: You pay more than 60 years of today's profit
  - name: Pledged shares
    weight: 1
    against: [{ field: acc_pledged_pct, op: ">", value: 20 }]
    bad: The founders have pledged more than 20% of their shares for loans
```


**`scout/screener/advice.py`**

```python
"""Suggestions: fixed rules that speak for or against a stock, and say why.

The rules are data, in plugins/advice.yaml. No language model decides here, so the same figures always
give the same suggestion, and every reason can be checked. A model may have marked a headline as serious.
That works like a word on the list below: it can hold back “Consider buying”, never cause it. The
rules know nothing about the person who asks: not the income, the debts, the goals or the nerves.
"""

import pathlib
import re
from typing import Any, Literal

import numpy as np
import pandas as pd
import yaml
from pydantic import Field, ValidationError

from scout.common import rules
from scout.common.contracts import Rule, Strict
from scout.common.extra_fields import ACCOUNT_FIELDS, TODAY_FIELDS
from scout_sdk import Params, Strategy

LARGE_SHARE_PCT = 25  # of all holdings in one stock
# Headlines that a person should read before doing anything. The words only raise a flag. They always
# count, also if a language model has read the headline and found nothing.
SERIOUS = re.compile(
    r"\b(resign\w*|auditor\w*|default\w*|fraud\w*|forensic|insolven\w*|bankrupt\w*|raid\w*|search and seizure|"
    r"penalt\w*|show cause|investigat\w*|suspen\w*|delist\w*|downgrad\w*|pledge\w*|encumbrance|"
    r"litigation|arrest\w*)\b",
    re.I,
)


class Check(Strict):
    name: str = Field(max_length=80)
    weight: float = Field(default=1, gt=0, le=10)
    speaks_for: list[Rule] = Field(default=[], alias="for")
    speaks_against: list[Rule] = Field(default=[], alias="against")
    good: str = ""
    bad: str = ""

    @property
    def fields(self) -> list[str]:
        return rules.names_in([*self.speaks_for, *self.speaks_against])


class Policy(Strict):
    consider_buying_from: float = Field(ge=-100, le=100)
    avoid_below: float = Field(ge=-100, le=100)
    checks: list[Check] = Field(min_length=1, max_length=40)


Check.model_rebuild()


def load(path: pathlib.Path, known: set[str]) -> Policy:
    try:
        policy = Policy(**yaml.safe_load(path.read_text(encoding="utf-8")))
        for c in policy.checks:
            if not c.fields:
                raise rules.RuleError(f"the check “{c.name}” has no criteria")
            rules.check([*c.speaks_for, *c.speaks_against], known)
    except FileNotFoundError:
        raise rules.RuleError(f"{path} is missing, so there are no suggestions") from None
    except (yaml.YAMLError, TypeError) as exc:
        raise rules.RuleError(f"{path.name} cannot be read: {exc}") from None
    except ValidationError as exc:
        first = exc.errors()[0]
        raise rules.RuleError(f"{path.name}, {'.'.join(map(str, first['loc']))}: {first['msg']}") from None
    if policy.avoid_below >= policy.consider_buying_from:
        raise rules.RuleError(f"{path.name}: avoid_below must be lower than consider_buying_from")
    return policy


def votes(checks: list[Check], f: pd.DataFrame) -> pd.DataFrame:
    """One column per check: 1 for, -1 against, 0 neither, empty if a figure is missing."""
    result = {}
    for i, c in enumerate(checks):
        good = rules.match_all(c.speaks_for, f) if c.speaks_for else pd.Series(False, index=f.index)
        bad = rules.match_all(c.speaks_against, f) if c.speaks_against else pd.Series(False, index=f.index)
        vote = pd.Series(np.where(bad, -1.0, np.where(good, 1.0, 0.0)), index=f.index)
        result[i] = vote.where(f[c.fields].notna().all(axis=1))
    return pd.DataFrame(result, index=f.index)


def score(checks: list[Check], v: pd.DataFrame) -> pd.Series:
    """The weighted balance from -100 to 100, or empty if nothing is known."""
    weight = np.array([c.weight for c in checks])
    # A check that can only speak against, and does not, is left out: silence is neither praise nor blame.
    counts = v.notna() & ((v != 0) | np.array([bool(c.speaks_for) for c in checks]))
    most = counts.to_numpy() @ weight
    balance = v.fillna(0).to_numpy() @ weight
    return pd.Series(np.where(most > 0, balance / np.where(most > 0, most, 1) * 100, np.nan), index=v.index)


Label = Literal["Consider buying", "Wait", "Avoid", "Keep", "Look closer", "Consider selling"]


def label(points: float, p: Policy, *, held: bool, flagged: bool) -> Label:
    if held:
        if points < p.avoid_below:
            return "Consider selling"
        return "Look closer" if flagged or points < 0 else "Keep"
    if points < p.avoid_below:
        return "Avoid"
    return "Consider buying" if points >= p.consider_buying_from and not flagged else "Wait"


def stop_distance(atr_pct: float) -> float | None:
    """A distance for a stop-loss: three average daily ranges, so that normal swings do not trigger it."""
    return None if pd.isna(atr_pct) else round(min(max(3 * float(atr_pct), 5.0), 20.0), 1)


def suggest(
    p: Policy, f: pd.DataFrame, holdings: list[dict[str, Any]], news: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    v = votes(p.checks, f)
    points = score(p.checks, v)
    held = {h["symbol"]: h for h in holdings}
    all_value = sum(h["quantity"] * h["last_price"] for h in holdings)
    out = []
    for symbol in f.index:
        row, vote = f.loc[symbol], v.loc[symbol]
        if pd.isna(points[symbol]):
            continue
        good = [c.good for i, c in enumerate(p.checks) if vote[i] == 1 and c.good]
        bad = [c.bad for i, c in enumerate(p.checks) if vote[i] == -1 and c.bad]
        mine = [n for n in news if n["symbol"] == symbol]
        for n in mine:
            n["flag"] = bool(SERIOUS.search(n["title"]) or n.get("serious"))
        mine.sort(
            key=lambda n: (not n["flag"], n.get("kind") == "routine notice")
        )  # what matters comes first
        serious = [n["title"] for n in mine if n["flag"]]
        private = []  # what only the owner may read, so it is never sent to a language model
        if serious:
            bad.append(f"Read this headline first: {serious[0]}")
        h, share = held.get(symbol), None
        if h and all_value > 0:
            share = h["quantity"] * h["last_price"] / all_value * 100
            if share > LARGE_SHARE_PCT:
                private.append(f"It makes up {share:.0f}% of your holdings already")
                bad += private
        used = dict.fromkeys(name for c in p.checks for name in c.fields)
        price = row["live_price"] if pd.notna(row.get("live_price")) else row["close"]
        out.append({
            "symbol": symbol, "name": str(row["name"]), "price": round(float(price), 2),
            "live": bool(pd.notna(row.get("live_price"))),
            "suggestion": label(float(points[symbol]), p, held=h is not None, flagged=bool(serious)),
            "score": round(float(points[symbol])), "for": good, "against": bad,
            "private": private, "figures": {k: round(float(row[k]), 2) for k in used if pd.notna(row[k])},
            "not_known": [c.name for i, c in enumerate(p.checks) if pd.isna(vote[i])],
            "accounts": bool(row[[a for a in ACCOUNT_FIELDS if a in f.columns]].notna().any()),
            "stop_pct": stop_distance(row["atr_pct"]), "news": mine,
            "held": None if h is None else {
                "quantity": h["quantity"], "average_price": h["average_price"], "share_pct": round(share or 0, 1),
                "gain_pct": round((float(price) / h["average_price"] - 1) * 100, 1) if h["average_price"] else None,
            },
        })  # fmt: skip
    return sorted(out, key=lambda x: (-x["score"], x["symbol"]))


def as_strategy(p: Policy) -> Strategy:
    """The price checks as a strategy, so that the backtest can say whether they ever helped."""
    checks = [c for c in p.checks if not TODAY_FIELDS.keys() & set(c.fields)]
    if not checks:
        raise rules.RuleError("there is no check on prices alone, so nothing can be tested on the past")

    def screen(f: pd.DataFrame, _: Params) -> pd.Series:
        return score(checks, votes(checks, f)) >= p.consider_buying_from

    return Strategy(
        id="advice", name="Price rules behind “Consider buying”", idea="", risk="", params=Params,
        rank_by="mom_12_1", descending=True, evidence=("close",), screen=screen, keywords=(), version="",
    )  # fmt: skip


def remarks(rows: list[dict[str, Any]]) -> list[str]:
    notes = [
        "These suggestions follow fixed rules. They do not know your income, debts, goals or other savings, "
        "and nobody registered with SEBI has checked them. The decision is yours."
    ]
    if rows and not any(r["accounts"] for r in rows):
        notes.append("No company accounts are imported, so only prices were judged.")
    return notes
```


**`scout/screener/app.py`**

```python
"""Screener service: strategies, custom criteria, backtests. It keeps no market data of its own."""

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import pathlib
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Any

import pandas as pd
import structlog
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from prometheus_client import Gauge

from scout.common import rules
from scout.common.config import CommonSettings
from scout.common.contracts import (
    AdviceRequest,
    BacktestRequest,
    ChosenStocks,
    CustomStrategy,
    ScreenRequest,
    ScreenResult,
    Selectable,
    StockTestRequest,
)
from scout.common.db import make_pool, ping
from scout.common.extra_fields import TODAY_FIELDS
from scout.common.plugins import PluginHost, watch
from scout.common.resilience import CircuitOpenError, ResilientClient, UpstreamError
from scout.common.service import create_app, require_internal
from scout.screener import advice, today
from scout.screener.backtest import backtest
from scout.screener.engine import MIN_HISTORY, Part, Recipe, fields_used, frame_from, run
from scout.screener.engine import settings as strategy_settings
from scout.screener.stock_test import stock_test
from scout_sdk import Strategy

log = structlog.get_logger()
settings = CommonSettings()  # type: ignore[call-arg]
pool = make_pool(settings.database_url, max_size=4)
plugins = PluginHost(settings.plugins_dir)
PRICES_AS_OF = Gauge("market_data_as_of_seconds", "Date of the newest prices, as a Unix time")
market = ResilientClient("marketdata", settings.marketdata_url, settings.internal_token, timeout=20)
CACHE_SECONDS = 60
TODAY_SECONDS = 10  # live prices and accounts
HISTORY_SECONDS = 600
KEEP_RUNS_DAYS = 365


class Snapshot:
    """The latest features, cached for a minute. If market data is down, the last copy is still
    served and marked stale: yesterday's prices are more useful than an error, if they say so."""

    def __init__(self) -> None:
        self.frame: pd.DataFrame | None = None
        self.as_of: date | None = None
        self.loaded = 0.0
        self.today: dict[str, Any] = {"quotes": [], "accounts": []}
        self.today_loaded = float("-inf")
        self.lock = asyncio.Lock()

    async def get(self) -> tuple[pd.DataFrame, date, bool]:
        async with self.lock:  # one refresh at a time, however many requests are waiting
            stale = False
            if self.frame is None or time.monotonic() - self.loaded > CACHE_SECONDS:
                try:
                    body = await market.request("GET", "/v1/features")
                except (UpstreamError, CircuitOpenError):
                    if self.frame is None:
                        raise
                    stale = True
                    log.warning("serving_stale_features", as_of=str(self.as_of))
                else:
                    if body["as_of"] is None:
                        raise HTTPException(409, "no market data yet: run the collector first")
                    self.frame, self.as_of = (
                        frame_from(body["rows"], plugins.current.fields),
                        date.fromisoformat(body["as_of"]),
                    )
                    PRICES_AS_OF.set(datetime.combine(self.as_of, datetime.min.time(), UTC).timestamp())
                    self.loaded = time.monotonic()
            if time.monotonic() - self.today_loaded > TODAY_SECONDS:
                try:
                    self.today = await market.request("GET", "/v1/today")
                except (UpstreamError, CircuitOpenError):
                    # An old price must not look like a live one. Accounts change slowly and may stay.
                    self.today = {"quotes": [], "accounts": self.today["accounts"]}
                self.today_loaded = time.monotonic()
            assert self.frame is not None and self.as_of is not None
            return today.join(self.frame, self.today), self.as_of, stale

    def expire(self) -> None:
        self.loaded = float("-inf")


snapshot = Snapshot()


async def forget_old_runs() -> None:
    """Once a day. Every replica does it; deleting twice does no harm."""
    while True:
        with contextlib.suppress(Exception):
            async with pool.connection() as conn:
                await conn.execute(
                    "delete from runs where created_at < now() - make_interval(days => %s)", (KEEP_RUNS_DAYS,)
                )
        await asyncio.sleep(86_400)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await pool.open()
    await asyncio.to_thread(plugins.refresh)  # before the service reports that it is ready
    tasks = [
        asyncio.create_task(watch(plugins, settings.plugins_check_seconds, after=snapshot.expire)),
        asyncio.create_task(forget_old_runs()),
    ]
    yield
    for task in tasks:
        task.cancel()
    await market.aclose()
    await pool.close()


app = create_app("screener", lifespan=lifespan, ready=lambda: ping(pool), log_level=settings.log_level)
api = APIRouter(prefix="/v1", dependencies=[Depends(require_internal(settings.internal_token))])


@app.exception_handler(rules.RuleError)
async def bad_rule(_: Request, exc: rules.RuleError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=422)


def version_of(definition: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()[:12]


async def saved_definitions(ids: list[str]) -> dict[str, dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute("select id, definition from custom_strategies where id = any(%s)", (ids,))
        return {r["id"]: r["definition"] for r in await cur.fetchall()}


async def resolve(req: Selectable) -> Recipe:
    """Turns IDs into strategies. A saved combination stands for the strategies it consists of."""
    catalogue = plugins.current.strategies  # one picture for the whole request
    asked = [req, *req.more]
    stored = await saved_definitions([p.strategy_id for p in asked if p.strategy_id not in catalogue])
    parts: list[Part] = []
    extra, need, saved_id, name = list(req.extra_rules), req.need, "", ""
    for i, p in enumerate(asked):
        if s := catalogue.get(p.strategy_id):
            parts.append(Part(s, p.params, p.weight))
            continue
        if p.strategy_id not in stored:
            raise HTTPException(404, f"no strategy with id {p.strategy_id}")
        c = CustomStrategy(**stored[p.strategy_id])
        if not c.parts:
            parts.append(
                Part(
                    rules.as_strategy(p.strategy_id, c, version_of(stored[p.strategy_id])), p.params, p.weight
                )
            )
            continue
        if i or p.params:
            raise rules.RuleError(f"“{c.name}” is a combination. Use it alone or first, without settings.")
        for q in c.parts:
            if q.strategy_id not in catalogue:
                raise HTTPException(404, f"“{c.name}” uses {q.strategy_id}, which no longer exists")
            parts.append(Part(catalogue[q.strategy_id], q.params, q.weight))
        extra, need = [*c.rules, *extra], need or c.need
        if not req.more:
            saved_id, name = p.strategy_id, c.name
    return Recipe(tuple(parts), tuple(extra), need or 1, saved_id, name)


@api.get("/strategies")
async def list_strategies() -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute("select id, definition from custom_strategies order by name")
        stored = [(r["id"], CustomStrategy(**r["definition"])) for r in await cur.fetchall()]
    catalogue = plugins.current.strategies
    listed: list[tuple[Strategy, bool, list[str]]] = [(s, False, []) for s in catalogue.values()]
    for id, c in stored:
        names = [
            catalogue[p.strategy_id].name if p.strategy_id in catalogue else p.strategy_id for p in c.parts
        ]
        listed.append((rules.as_strategy(id, c, ""), True, names))
    return [
        {
            "id": s.id, "name": s.name, "custom": custom, "parts": names, "version": s.version,
            "idea": s.idea or (f"Combines {', '.join(names)}." if names else ""),
            "risk": s.risk, "keywords": s.keywords, "rank_by": s.rank_by, "descending": s.descending,
            "params": s.params.model_json_schema().get("properties", {}),
        }
        for s, custom, names in listed
    ]  # fmt: skip


@api.get("/fields")
async def fields() -> dict[str, str]:
    return plugins.current.fields | TODAY_FIELDS


@api.get("/plugins")
async def plugin_status() -> list[dict[str, Any]]:
    return [dataclasses.asdict(s) for s in plugins.current.status]


@api.post("/screens")
async def screen(req: ScreenRequest) -> ScreenResult:
    recipe = await resolve(req)
    frame, as_of, stale = await snapshot.get()
    result = await asyncio.to_thread(run, recipe, frame, req, as_of=as_of, stale=stale)
    async with pool.connection() as conn:
        await conn.execute(
            """insert into runs (id, strategy_id, strategy_version, request, as_of, matched, symbols)
               values (%s, %s, %s, %s, %s, %s, %s)""",
            (
                result.run_id,
                recipe.key,
                recipe.version,
                req.model_dump_json(),
                as_of,
                result.matched,
                [r.symbol for r in result.rows],
            ),
        )
    return result


@api.post("/custom-strategies", status_code=201)
async def save_custom(c: CustomStrategy) -> dict[str, str]:
    known = plugins.current.fields | TODAY_FIELDS
    rules.check(c.rules, known)
    if c.rank_by not in known:
        raise rules.RuleError(f"unknown field: {c.rank_by}")
    for p in c.parts:
        if (s := plugins.current.strategies.get(p.strategy_id)) is None:
            raise rules.RuleError(
                f"{p.strategy_id} cannot be part of a combination: it is not a strategy file"
            )
        strategy_settings(s, p.params)  # refuses wrong settings now, not at the first use
    slug = re.sub(r"[^a-z0-9]+", "_", c.name.lower()).strip("_") or uuid.uuid4().hex[:8]
    async with pool.connection() as conn:
        cur = await conn.execute(
            """insert into custom_strategies (id, name, definition) values (%s, %s, %s)
               on conflict (id) do nothing returning id""",
            (f"custom_{slug}", c.name, json.dumps(c.model_dump(exclude_none=True))),
        )
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(409, "a strategy with this name exists already")
    return {"id": row["id"]}


@api.delete("/custom-strategies/{strategy_id}")
async def delete_custom(strategy_id: str) -> dict[str, int]:
    async with pool.connection() as conn:
        cur = await conn.execute("delete from custom_strategies where id = %s", (strategy_id,))
    if cur.rowcount == 0:
        raise HTTPException(404, "no such custom strategy")
    return {"deleted": cur.rowcount}


async def testable(req: Selectable) -> Recipe:
    recipe = await resolve(req)
    if of_today := sorted(fields_used(recipe) & TODAY_FIELDS.keys()):
        raise rules.RuleError(
            f"{', '.join(of_today)} cannot be tested on the past: only today's value is known, and using it "
            "for earlier years would be looking into the future"
        )
    return recipe


@api.post("/backtests")
async def run_backtest(req: BacktestRequest) -> dict[str, Any]:
    recipe = await testable(req)
    return await asyncio.to_thread(backtest, recipe, await history.get(), req)


@api.post("/backtests/stocks")
async def run_stock_test(req: StockTestRequest) -> dict[str, Any]:
    recipe = await testable(req)
    return await asyncio.to_thread(stock_test, recipe, await history.get(), req)


class History:
    """What was known at the end of each month. Kept for some minutes, because people try a strategy on
    one stock after another, and loading five years takes longer than testing them."""

    def __init__(self) -> None:
        self.frames: list[tuple[date, pd.DataFrame]] = []
        self.loaded, self.fields = float("-inf"), set[str]()
        self.lock = asyncio.Lock()

    async def get(self) -> list[tuple[date, pd.DataFrame]]:
        async with self.lock:
            fields = plugins.current.fields
            if time.monotonic() - self.loaded > HISTORY_SECONDS or self.fields != set(fields):
                frames = []
                for day in await market.request("GET", "/v1/features/month-ends"):
                    body = await market.request("GET", "/v1/features", params={"as_of": day})
                    frames.append((date.fromisoformat(day), frame_from(body["rows"], fields)))
                if len(frames) < 3:  # not kept, so that a sync counts at once
                    raise HTTPException(409, "not enough history for a backtest")
                self.frames, self.loaded, self.fields = frames, time.monotonic(), set(fields)
            return self.frames


history = History()


# ---------- suggestions ----------
def policy() -> advice.Policy:
    """Read for each request, so a change in the file counts at once."""
    return advice.load(
        pathlib.Path(settings.plugins_dir) / "advice.yaml", {*plugins.current.fields, *TODAY_FIELDS}
    )


@api.post("/advice")
async def suggestions(req: AdviceRequest) -> dict[str, Any]:
    p = policy()
    frame, as_of, stale = await snapshot.get()
    holdings = await market.request("GET", "/v1/holdings")
    if req.scope == "holdings":
        wanted = [h["symbol"] for h in holdings if h["symbol"] in frame.index]
    elif req.scope == "symbols":
        wanted = [s for s in dict.fromkeys(req.symbols) if s in frame.index]
    else:
        ok = frame[
            (frame["turnover_cr_20d"] >= req.min_turnover_cr) & (frame["history_sessions"] >= MIN_HISTORY)
        ]
        points = advice.score(p.checks, advice.votes(p.checks, ok)).sort_index()
        wanted = list(points.sort_values(ascending=False, kind="stable").index[: req.limit])
    news = await market.request("GET", "/v1/news", params={"symbol": wanted[:50]}) if wanted else []
    rows = advice.suggest(p, frame.loc[wanted], holdings, news)
    return {"as_of": as_of, "stale": stale, "rows": rows, "notes": advice.remarks(rows)}


@api.post("/advice/backtest")
async def test_the_rules() -> dict[str, Any]:
    req = BacktestRequest(strategy_id="advice")
    return await asyncio.to_thread(
        backtest, Recipe((Part(advice.as_strategy(policy()), {}),)), await history.get(), req
    )


@api.post("/advice/backtest/stocks")
async def test_the_rules_on_stocks(req: ChosenStocks) -> dict[str, Any]:
    recipe = Recipe((Part(advice.as_strategy(policy()), {}),))
    test = StockTestRequest(strategy_id="advice", symbols=req.symbols)
    return await asyncio.to_thread(stock_test, recipe, await history.get(), test)


app.include_router(api)
```


**`tests/unit/test_backtest.py`**

```python
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from scout.common.contracts import BacktestRequest, CustomStrategy
from scout.common.rules import as_strategy
from scout.screener.backtest import backtest
from scout.screener.engine import Part, Recipe
from scout_sdk import FIELDS

LOW_RSI = as_strategy(
    "custom_x", CustomStrategy(name="low rsi", rules=[{"field": "rsi14", "op": "<", "value": 50}]), "v1"
)


def market(months: int, edge: float, seed=0) -> list[tuple[date, pd.DataFrame]]:
    """40 stocks. Those with an RSI below 50 return `edge` percent more in the following month."""
    rng = np.random.default_rng(seed)
    price, frames = np.full(40, 100.0), []
    for m in range(months):
        f = pd.DataFrame(np.nan, index=[f"S{i:02d}" for i in range(40)], columns=list(FIELDS))
        f["rsi14"] = rng.uniform(20, 80, 40)
        f["close"], f["turnover_cr_20d"], f["history_sessions"] = price, 100.0, 500.0
        frames.append((date(2020, 1, 1) + timedelta(days=30 * m), f))
        price = price * (1 + rng.normal(0.5, 4, 40) / 100 + (f["rsi14"].to_numpy() < 50) * edge / 100)
    return frames


def run(frames, **kw):
    return backtest(
        Recipe((Part(LOW_RSI, {}),)), frames, BacktestRequest(strategy_id="custom_x", limit=40, **kw)
    )


def test_finds_a_planted_edge():
    r = run(market(60, edge=3), cost_pct_per_trade_side=0)
    assert r["average_monthly_excess_pct"] == pytest.approx(1.5, abs=0.4)  # half the universe has the edge
    assert r["t_statistic"] > 3 and "more than luck" in r["reading"]


def test_pure_noise_is_reported_as_unproven():
    unproven = sum(
        "unproven" in run(market(60, edge=0, seed=s), cost_pct_per_trade_side=0)["reading"] for s in range(20)
    )
    assert unproven >= 19


def test_costs_are_charged_for_replaced_stocks_only():
    frames = market(3, edge=0)
    for _, f in frames:
        f["rsi14"] = [30.0] * 5 + [70.0] * 35  # the same five stocks each month
    free, paid = run(frames, cost_pct_per_trade_side=0), run(frames, cost_pct_per_trade_side=0.5)
    cost = [
        a["picks_return"] - b["picks_return"] for a, b in zip(free["periods"], paid["periods"], strict=True)
    ]
    assert cost == pytest.approx([1.0, 0.0], abs=0.011)


def test_short_tests_are_not_interpreted():
    assert run(market(10, edge=5))["reading"].startswith("Too few")
```


**`tests/unit/test_stock_test.py`**

```python
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from scout.common.contracts import CustomStrategy, StockTestRequest
from scout.common.rules import RuleError, as_strategy
from scout.screener.engine import Part, Recipe
from scout.screener.stock_test import follow, luck, separate, stock_test
from scout_sdk import FIELDS
from tests.helpers import catalogue

LOW_RSI = as_strategy(
    "custom_x", CustomStrategy(name="low rsi", rules=[{"field": "rsi14", "op": "<", "value": 50}]), "v1"
)


def market(months=60, edge=0.0, drift=0.5, seed=0, stay=0.5) -> list[tuple[date, pd.DataFrame]]:
    """Six stocks. A low RSI tends to stay low for a while. In a month that begins with a low RSI, a
    stock returns `edge` percent more."""
    rng = np.random.default_rng(seed)
    names = ["ONE", "TWO", "C", "D", "E", "F"]
    price, low, frames = np.full(6, 100.0), rng.random(6) < 0.4, []
    for m in range(months):
        f = pd.DataFrame(np.nan, index=names, columns=list(FIELDS))
        f.insert(0, "name", names)
        f["rsi14"] = np.where(low, 30.0, 70.0)
        f["close"], f["turnover_cr_20d"], f["history_sessions"] = price, 100.0, 500.0
        frames.append((date(2020, 1, 1) + timedelta(days=30 * m), f))
        price = price * (1 + (rng.normal(drift, 6, 6) + low * edge) / 100)
        low = np.where(rng.random(6) < stay, low, rng.random(6) < 0.4)
    return frames


def run(frames, *symbols, strategy=LOW_RSI, params=None, **kw):
    request = StockTestRequest(strategy_id="x", symbols=list(symbols or ["ONE"]), **kw)
    return stock_test(Recipe((Part(strategy, params or {}),)), frames, request)


def test_finds_planted_timing():
    r = run(market(120, edge=12, seed=1))
    main = r["horizons"][1]
    assert main["separate"] >= 10 and main["average_pct"] > main["usual_pct"] + 3 and main["luck_pct"] <= 5
    assert "better than usual" in r["reading"] and "not a proof" in r["reading"]
    assert "worse than usual" in run(market(120, edge=-12, seed=1))["reading"]


def test_luck_is_rarely_mistaken_for_skill():
    hints = sum("a hint, not a proof" in run(market(60, seed=s))["reading"].lower() for s in range(60))
    assert hints <= 7  # about one in twenty is expected


def test_a_stock_that_simply_rose_earns_no_praise():
    r = run(market(60, drift=4, seed=3))
    main = r["horizons"][1]
    assert main["average_pct"] > 8  # it looks brilliant
    assert abs(main["average_pct"] - main["usual_pct"]) < 4 and "better than usual" not in r["reading"]


def test_few_occasions_are_not_interpreted():
    assert run(market(20, edge=30))["reading"].startswith("Only")


def test_neighbouring_months_are_one_occasion():
    assert [separate([0, 1, 2, 3], gap) for gap in (1, 3, 6)] == [4, 2, 1]
    assert separate([5, 5, 9], 3) == 2 and separate([], 3) == 0


def test_the_pattern_is_compared_with_every_other_position():
    after, hit = np.array([9.0, 1, 1, 1]), np.array([True, False, False, False])
    assert luck([(after, hit)]) == 25  # only one of four positions is as good
    assert luck([(after, ~hit | hit)]) is None and luck([(after, hit & ~hit)]) is None


def test_following_the_rule_by_hand():
    close, hit = np.array([100.0, 110, 55, 110]), np.array([True, False, True, True])
    r = follow(close, hit, cost=0.0)
    # inside for +10%, outside for -50%, inside for +100%
    assert (r["rule_total_pct"], r["hold_total_pct"], r["months_invested"]) == (120.0, 10.0, 2)
    assert (r["rule_worst_fall_pct"], r["hold_worst_fall_pct"]) == (0.0, -50.0)
    paid = follow(close, hit, cost=0.01)  # in, out, in, out: four times 1%
    assert paid["rule_total_pct"] == pytest.approx((2.2 * 0.99**4 - 1) * 100, abs=0.06)
    assert paid["hold_total_pct"] == pytest.approx((1.1 * 0.99**2 - 1) * 100, abs=0.06)


def test_what_is_not_known_yet_stays_empty():
    frames = market(30, seed=2)
    frames[-1][1]["rsi14"] = 30.0  # both match on the last day
    r = run(frames, "ONE", "TWO")
    newest = [o for o in r["occasions"] if o["date"] == r["last"]]
    assert len(newest) == 2 and all(v is None for o in newest for v in o["after"].values())
    counted = [h["matches"] for h in r["horizons"]]
    assert counted == sorted(counted, reverse=True) and counted[0] < len(r["occasions"]) + 1


def test_the_future_does_not_change_past_matches():
    frames = market(30, seed=2)
    before = {(o["date"], o["symbol"]) for o in run(frames[:-5])["occasions"]}
    after = {(o["date"], o["symbol"]) for o in run(frames)["occasions"]}
    assert before == {x for x in after if x[0] <= frames[-6][0]}


def test_strategies_still_see_all_stocks():
    """ "The strongest 20%" is a question about all stocks, also when only one of them is tested."""
    frames = market(12)
    for _, f in frames:
        f["mom_12_1"] = [50, 40, 30, 20, 10, 5]
        f["close"] = f["sma200"] = 100.0
        f["volatility_63d"] = 20.0
    s, settings = catalogue().strategies["momentum_12_1"], {"top_percent": 20}
    assert run(frames, "ONE", strategy=s, params=settings)["stocks"][0]["matches"] == 12
    assert run(frames, "E", strategy=s, params=settings)["stocks"][0]["matches"] == 0


def test_stocks_that_cannot_be_tested_are_named():
    frames = market(30)
    for _, f in frames:
        f.loc["TWO", "history_sessions"] = 100
    r = run(frames, "ONE", "TWO", "NOPE")
    assert [x["symbol"] for x in r["not_tested"]] == ["TWO", "NOPE"] and len(r["stocks"]) == 1
    with pytest.raises(RuleError, match="not in your stock list"):
        run(frames, "NOPE")


def test_costs_and_the_price_line():
    free, paid = run(market(30), cost_pct_per_trade_side=0), run(market(30), cost_pct_per_trade_side=0.5)
    assert free["horizons"][0]["average_pct"] - paid["horizons"][0]["average_pct"] == pytest.approx(
        1, abs=0.02
    )
    assert (
        len(free["prices"]) == 30
        and sum(p["matched"] for p in free["prices"]) == free["stocks"][0]["matches"]
    )
    assert run(market(30), "ONE", "TWO")["prices"] == []
```


**`tests/unit/test_advice.py`**

```python
import pathlib

import numpy as np
import pandas as pd
import pytest

from scout.common.extra_fields import TODAY_FIELDS
from scout.common.rules import RuleError
from scout.screener import advice, today
from scout_sdk import FIELDS

KNOWN = {*FIELDS, *TODAY_FIELDS}
POLICY = advice.load(pathlib.Path("plugins/advice.yaml"), KNOWN)
GOOD = {"close": 110, "sma200": 100, "sma200_slope_20d": 1, "mom_12_1": 30, "pct_from_sma50": 3, "volatility_63d": 20,
        "turnover_cr_20d": 100, "atr_pct": 2, "acc_roce_pct": 25, "acc_profit_growth_3y_pct": 20, "acc_debt_to_equity": 0.1,
        "acc_pe": 18, "acc_pledged_pct": 0, "live_change_pct": 1, "live_price": 111}  # fmt: skip
BAD = {"close": 90, "sma200": 100, "sma200_slope_20d": -1, "mom_12_1": -30, "pct_from_sma50": 30, "volatility_63d": 60,
       "turnover_cr_20d": 1, "atr_pct": 9, "acc_roce_pct": 2, "acc_profit_growth_3y_pct": -5, "acc_debt_to_equity": 3,
       "acc_pe": 90, "acc_pledged_pct": 50, "live_change_pct": -8, "live_price": 85}  # fmt: skip


def frame(**stocks):
    f = pd.DataFrame(stocks).T.reindex(columns=sorted(KNOWN)).astype(float)
    f.insert(0, "name", f.index)
    return f


def one(values, holdings=(), news=()):
    return advice.suggest(POLICY, frame(X=values), list(holdings), list(news))[0]


def held(share=10.0):
    return [
        {"symbol": "X", "quantity": share, "average_price": 1.0, "last_price": 1.0},
        {"symbol": "OTHER", "quantity": 100 - share, "average_price": 1.0, "last_price": 1.0},
    ]


def test_clear_cases():
    a, b = one(GOOD), one(BAD)
    assert (a["suggestion"], a["score"], a["against"]) == ("Consider buying", 100, [])
    assert (b["suggestion"], b["score"], b["for"]) == ("Avoid", -100, [])
    assert one(GOOD, held())["suggestion"] == "Keep" and one(BAD, held())["suggestion"] == "Consider selling"


def test_every_reason_belongs_to_a_figure():
    a = one(GOOD | {"acc_roce_pct": 3})
    assert "It earns less than 8% on the capital it uses" in a["against"] and a["score"] < 100


def test_missing_figures_are_named_and_not_guessed():
    without = {k: v for k, v in GOOD.items() if not k.startswith(("acc_", "live_"))}
    a = one(without)
    assert a["score"] == 100 and "Debt" in a["not_known"] and not a["accounts"]
    assert "only prices" in " ".join(advice.remarks([a]))
    assert advice.suggest(POLICY, frame(X={"close": 1}), [], []) == []  # nothing known: no suggestion


def test_silence_of_a_warning_check_is_not_praise():
    assert one(GOOD)["score"] == one({k: v for k, v in GOOD.items() if k != "acc_pledged_pct"})["score"]


@pytest.mark.parametrize(
    "title", ["Auditor resigns", "Penalty by SEBI", "Promoter pledges shares", "Fraud reported"]
)
def test_a_serious_headline_stops_a_buy_suggestion(title):
    news = [{"symbol": "X", "title": title, "url": "https://x.y/z", "source": "t", "published": None}]
    a = one(GOOD, news=news)
    assert a["suggestion"] == "Wait" and title in a["against"][-1]
    assert one(GOOD, held(), news)["suggestion"] == "Look closer"


def test_an_ordinary_headline_changes_nothing():
    news = [
        {
            "symbol": "X",
            "title": "Board meeting on results",
            "url": "https://x.y/z",
            "source": "t",
            "published": None,
        }
    ]
    assert one(GOOD, news=news)["suggestion"] == "Consider buying"


def test_too_much_in_one_stock_is_mentioned():
    assert any("60% of your holdings" in x for x in one(GOOD, held(60))["against"])
    assert one(GOOD, held(60))["held"]["share_pct"] == 60


@pytest.mark.parametrize(("atr", "stop"), [(0.5, 5), (3, 9), (30, 20), (np.nan, None)])
def test_stop_distance_follows_the_daily_range(atr, stop):
    assert advice.stop_distance(atr) == stop


def test_only_price_checks_go_into_the_backtest():
    s = advice.as_strategy(POLICY)
    f = frame(A=GOOD, B=BAD).drop(columns=list(TODAY_FIELDS))
    assert list(s.screen(f, s.params())) == [True, False]


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("consider_buying_from: 40", "avoid_below"),
        ("{consider_buying_from: 1, avoid_below: 5, checks: [{name: x, for: [{field: close, op: '>', value: 1}]}]}", "lower"),
        ("{consider_buying_from: 9, avoid_below: 5, checks: [{name: x, for: [{field: nope, op: '>', value: 1}]}]}", "nope"),
        ("{consider_buying_from: 9, avoid_below: 5, checks: [{name: x}]}", "no criteria"),
        ("[", "cannot be read"),
    ],
)  # fmt: skip
def test_a_broken_file_is_explained(tmp_path, text, reason):
    (tmp_path / "advice.yaml").write_text(text)
    with pytest.raises(RuleError, match=reason):
        advice.load(tmp_path / "advice.yaml", KNOWN)


def test_live_figures_are_calculated_from_the_quote():
    f = frame(A={"close": 100, "sma200": 80, "high_52w": 120}, B={"close": 1}).drop(
        columns=list(TODAY_FIELDS)
    )
    quotes = [{"symbol": "A", "price": 126.0, "previous_close": 120.0, "open": None, "at": "x"}]
    out = today.join(f, {"quotes": quotes, "accounts": [{"symbol": "B", "data": {"acc_pe": 7}}]})
    assert out.at["A", "live_change_pct"] == pytest.approx(5) and out.at[
        "A", "live_pct_from_52w_high"
    ] == pytest.approx(5)
    assert (
        np.isnan(out.at["A", "live_from_open_pct"])
        and np.isnan(out.at["B", "live_price"])
        and out.at["B", "acc_pe"] == 7
    )
```


**`tests/integration/test_screener.py`**

```python
"""The screener service through its own API, with a real Postgres and a stand-in for market data."""

import json
import os

import httpx
import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://unused")

from scout.common.db import make_pool  # noqa: E402
from scout.common.resilience import UpstreamError  # noqa: E402
from scout.screener import app as service  # noqa: E402
from scout_sdk import FIELDS  # noqa: E402
from tests.helpers import catalogue, cross_section  # noqa: E402
from tests.samples import END, demo_frames  # noqa: E402

pytestmark = pytest.mark.integration


class Market:
    def __init__(self):
        frame = cross_section(demo_frames(40, 700)).reset_index(names="symbol")
        self.rows = json.loads(frame[["symbol", "name", *FIELDS]].to_json(orient="records"))
        self.down = False
        self.quotes, self.accounts, self.news = [], [], []
        self.months, self.month_ends_asked = ["2026-01-30", "2026-02-27", "2026-03-31", "2026-04-30"], 0

    async def request(self, _, path, **kw):
        if self.down:
            raise UpstreamError("marketdata", None, "down")
        if path == "/v1/today":
            return {"quotes": self.quotes, "accounts": self.accounts}
        if path == "/v1/holdings":
            return [{"symbol": "DEMO01", "quantity": 10, "average_price": 100, "last_price": 100}]
        if path == "/v1/news":
            return [n for n in self.news if n["symbol"] in kw["params"]["symbol"]]
        if path == "/v1/features/month-ends":
            self.month_ends_asked += 1
            return self.months
        return {"as_of": END.isoformat(), "rows": self.rows}


@pytest.fixture
async def api(url, monkeypatch):
    market = Market()
    async with make_pool(url("screener")) as pool:
        async with pool.connection() as c:
            await c.execute("truncate runs, custom_strategies")
        monkeypatch.setattr(service, "pool", pool)
        monkeypatch.setattr(service, "market", market)
        monkeypatch.setattr(service, "snapshot", service.Snapshot())
        monkeypatch.setattr(service, "history", service.History())
        monkeypatch.setattr(service.plugins, "current", catalogue())
        headers = {"x-internal-token": service.settings.internal_token}
        transport = httpx.ASGITransport(service.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://screener", headers=headers) as c:
            c.market, c.pool = market, pool
            yield c


async def test_a_screen_is_answered_and_recorded(api):
    r = (await api.post("/v1/screens", json={"strategy_id": "momentum_12_1"})).json()
    assert r["matched"] == len(r["rows"]) > 0 and not r["stale"]
    async with api.pool.connection() as c:
        row = await (await c.execute("select strategy_id, symbols from runs")).fetchone()
    assert row["strategy_id"] == "momentum_12_1" and row["symbols"] == [x["symbol"] for x in r["rows"]]


async def test_a_combination_can_be_saved_run_and_deleted(api):
    parts = [{"strategy_id": "momentum_12_1", "weight": 2}, {"strategy_id": "low_volatility_trend"}]
    body = {"name": "Strong and calm", "parts": parts, "need": 1}
    saved = await api.post("/v1/custom-strategies", json=body)
    assert saved.json() == {"id": "custom_strong_and_calm"}
    assert (await api.post("/v1/custom-strategies", json=body)).status_code == 409
    r = (await api.post("/v1/screens", json={"strategy_id": "custom_strong_and_calm"})).json()
    assert r["strategy_name"] == "Strong and calm" and [p["weight"] for p in r["parts"]] == [2, 1]
    assert (await api.delete("/v1/custom-strategies/custom_strong_and_calm")).status_code == 200


async def test_without_market_data_the_last_copy_is_used_and_marked(api):
    api.market.down = True
    assert (await api.post("/v1/screens", json={"strategy_id": "golden_cross"})).status_code == 502
    api.market.down = False
    await api.post("/v1/screens", json={"strategy_id": "golden_cross"})
    api.market.down = True
    service.snapshot.expire()
    assert (await api.post("/v1/screens", json={"strategy_id": "golden_cross"})).json()["stale"] is True


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"strategy_id": "nope"}, 404),
        ({"strategy_id": "golden_cross", "params": {"within_sessions": -5}}, 422),
        ({"strategy_id": "golden_cross", "extra_rules": [{"field": "nope", "op": "<", "value": 1}]}, 422),
    ],
)
async def test_mistakes_are_explained(api, body, status):
    r = await api.post("/v1/screens", json=body)
    assert r.status_code == status and r.json()["detail"]


async def test_live_prices_and_accounts_can_be_criteria_but_not_in_the_backtest(api):
    rule = {"field": "live_change_pct", "op": ">", "value": 1}
    body = {"strategy_id": "volume_surge", "params": {"min_vol_ratio": 0.01, "min_change_pct": 0}}
    r = await api.post("/v1/screens", json=body | {"extra_rules": [rule]})
    assert r.status_code == 422 and "scripts/live.sh" in r.json()["detail"]
    hit = (await api.post("/v1/screens", json=body)).json()["rows"][0]["symbol"]
    api.market.quotes = [{"symbol": hit, "price": 105, "previous_close": 100, "open": 101}]
    api.market.accounts = [{"symbol": hit, "data": {"acc_pe": 12}}]
    service.snapshot.today_loaded = float("-inf")
    pe = {"field": "acc_pe", "op": "<", "value": 20}
    r = (await api.post("/v1/screens", json=body | {"extra_rules": [rule, pe]})).json()
    assert [x["symbol"] for x in r["rows"]] == [hit]
    assert r["rows"][0]["metrics"]["live_change_pct"] == 5 and r["rows"][0]["metrics"]["acc_pe"] == 12
    r = await api.post("/v1/backtests", json=body | {"extra_rules": [pe]})
    assert r.status_code == 422 and "looking into the future" in r.json()["detail"]


async def test_live_prices_disappear_when_market_data_is_down(api):
    api.market.quotes = [{"symbol": "DEMO02", "price": 105, "previous_close": 100, "open": 101}]
    frame, _, _ = await service.snapshot.get()
    assert frame.at["DEMO02", "live_price"] == 105
    api.market.down = True
    service.snapshot.today_loaded = float("-inf")
    frame, _, _ = await service.snapshot.get()
    assert frame["live_price"].isna().all()


async def test_suggestions(api):
    r = (await api.post("/v1/advice", json={"scope": "best", "limit": 5, "min_turnover_cr": 0})).json()
    assert len(r["rows"]) == 5 and [x["score"] for x in r["rows"]] == sorted(
        (x["score"] for x in r["rows"]), reverse=True
    )
    assert any("SEBI" in n for n in r["notes"]) and any("only prices" in n for n in r["notes"])
    mine = (await api.post("/v1/advice", json={"scope": "holdings"})).json()["rows"]
    assert [x["symbol"] for x in mine] == ["DEMO01"] and mine[0]["held"]["quantity"] == 10
    assert mine[0]["suggestion"] in ("Keep", "Look closer", "Consider selling")


async def test_the_rules_can_be_tested_on_the_past(api):
    r = await api.post("/v1/advice/backtest")
    assert r.status_code == 200 and r.json()["months"] == 3


async def test_chosen_stocks_on_the_past(api):
    body = {"strategy_id": "volume_surge", "params": {"min_vol_ratio": 0.01, "min_change_pct": 0}}
    r = await api.post(
        "/v1/backtests/stocks", json=body | {"symbols": ["DEMO01", "NOPE"], "min_turnover_cr": 0}
    )
    assert r.status_code == 422 and "less than a year" in r.json()["detail"]  # only four months
    api.market.months = [f"{2023 + m // 12}-{m % 12 + 1:02d}-28" for m in range(24)]
    service.history.loaded = float("-inf")
    r = await api.post(
        "/v1/backtests/stocks", json=body | {"symbols": ["DEMO01", "NOPE"], "min_turnover_cr": 0}
    )
    assert r.status_code == 200, r.text
    assert [x["symbol"] for x in r.json()["not_tested"]] == ["NOPE"] and r.json()["stocks"][0][
        "months_tested"
    ] == 24
    pe = {"field": "acc_pe", "op": "<", "value": 20}
    r = await api.post("/v1/backtests/stocks", json=body | {"symbols": ["DEMO01"], "extra_rules": [pe]})
    assert r.status_code == 422 and "looking into the future" in r.json()["detail"]
    r = await api.post("/v1/advice/backtest/stocks", json={"symbols": ["DEMO01"]})
    assert r.status_code == 200 and "Price rules" in r.json()["strategy_name"]


async def test_history_is_loaded_once(api):
    for _ in range(3):
        assert (await api.post("/v1/backtests", json={"strategy_id": "golden_cross"})).status_code == 200
    assert api.market.month_ends_asked == 1
```


## Test this step

```bash test
docker compose -f docker-compose.test.yml up -d --wait
.venv/bin/python -m pytest -q tests/unit/test_backtest.py tests/unit/test_stock_test.py tests/unit/test_advice.py
.venv/bin/python -m pytest -q -m integration tests/integration/test_screener.py
```

Expected: `37 passed` and then `12 passed`. Both backtests are tested in both directions: they must find an advantage that was planted in the data, and find none in pure noise.

## Try it alone

It needs prices, so start market data from step 5 in one terminal and load it:

```bash
.venv/bin/python scripts/alone.py db
.venv/bin/python scripts/alone.py marketdata       # terminal 1
.venv/bin/python scripts/alone.py load             # terminal 2
.venv/bin/python scripts/alone.py screener         # terminal 2, keeps running
```

In a third terminal:

```bash
.venv/bin/python scripts/alone.py call screener POST /v1/screens \
  '{"strategy_id": "momentum_12_1", "more": [{"strategy_id": "low_volatility_trend"}], "need": 2, "limit": 3}'
.venv/bin/python scripts/alone.py call screener POST /v1/backtests '{"strategy_id": "momentum_12_1"}' | head -30
```

The same strategy on one stock. Read the line `reading` first:

```bash
.venv/bin/python scripts/alone.py call screener POST /v1/backtests/stocks \
  '{"strategy_id": "low_volatility_trend", "symbols": ["DEMO04"]}' | head -50
```

Ask for suggestions, and test their rules on the past:

```bash
.venv/bin/python scripts/alone.py call screener POST /v1/advice '{"scope": "best", "limit": 2}'
.venv/bin/python scripts/alone.py call screener POST /v1/advice/backtest | head -14
```

Three experiments:

- **Change a rule while it runs.** In `plugins/advice.yaml`, set `consider_buying_from` to 95 and ask again.

- **Add a strategy while it runs.** Copy a file in `plugins/strategies/` and change its `id` and `name`. After about ten seconds, `call screener GET /v1/strategies` lists it. Delete the copy, and it is gone.
- **Take the neighbour away.** Stop market data, wait 65 seconds, and run the screen again. It still answers, now with `"stale": true`.

## If it fails

| You see | Do this |
|---|---|
| HTTP 409, `no market data yet` | Run `scripts/alone.py load` |
| HTTP 502 or 503 | Market data does not run, or its circuit is open. Start it and wait 30 seconds |

## Done

```bash
git add . && git commit -m "Step 7: screener"
```
