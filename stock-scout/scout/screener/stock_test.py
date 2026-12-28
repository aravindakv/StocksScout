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
from scout.common.tax import in_words
from scout.screener.engine import Recipe, select
from scout.screener.taxed import follow_money

HORIZONS = (1, 3, 6)  # months after the signal
MAIN = 3  # the verdict looks at this one only: choosing the best of three afterwards would be cheating
ENOUGH = 10  # separate occasions
LUCK_PCT = 5.0
CAVEATS = [
    "Only month ends are looked at. A signal that came and went within a month is not seen.",
    "You choose the stock today, knowing that it survived. Companies that failed are not in your list.",
    "It assumes trades at the closing price that produced the signal. Dividends are left out, and only "
    "the columns “after tax” include tax.",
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


def after_tax(
    days: Sequence[date], close: np.ndarray, hit: np.ndarray, amount: float, cost: float
) -> dict[str, Any]:
    """The same two ways, with capital gains tax. Each stock is taxed as if it were the only one."""
    frame = pd.DataFrame({"x": close})
    both = {
        "rule": follow_money(days, frame, [["x"] if h else [] for h in hit], amount=amount, cost=cost),
        "hold": follow_money(days, frame, [["x"]] * len(days), amount=amount, cost=cost),
    }
    return {f"{k}_after_tax_pct": v["total_pct"] for k, v in both.items()} | {
        f"{k}_tax": v["tax"] for k, v in both.items()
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
                **after_tax(
                    [d for d, there in zip(days, span, strict=True) if there],
                    close.loc[span, s].to_numpy(),
                    hit.loc[span, s].to_numpy(),
                    req.amount,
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
        "amount": req.amount,
        "tax_rules": in_words(),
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
