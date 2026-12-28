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
from scout.screener.engine import Recipe, select, spread_out
from scout.screener.taxed import comparison

CAVEATS = [
    "Survivorship bias: the test uses today's universe, so stocks that failed or left the index are missing. "
    "Real results would usually have been worse.",
    "It assumes trades at the closing price that produced the signal. The monthly figures are before tax; "
    "the part “After tax” shows what the tax takes.",
    "Trying many parameters and keeping the best one overstates what to expect. Hold back a period to check.",
]


def backtest(r: Recipe, frames: list[tuple[date, pd.DataFrame]], req: BacktestRequest) -> dict[str, Any]:
    periods: list[dict[str, Any]] = []
    previous: set[str] = set()
    targets: list[list[str]] = []
    average: list[float] = []
    for (day, now), (_, later) in zip(frames, frames[1:], strict=False):
        sel = select(r, now, min_turnover_cr=req.min_turnover_cr)
        held = [x for x in spread_out(sel.matched, r.per_sector).index[: req.limit] if x in later.index]
        eligible = sel.universe.index.intersection(later.index)
        targets.append(held)
        if eligible.empty:
            average.append(0.0)
            continue
        returns = (later.loc[eligible, "close"] / now.loc[eligible, "close"] - 1) * 100
        benchmark = float(returns.mean())
        average.append(benchmark)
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
        "after_tax": after_tax(frames, targets, average, req) if n else None,
    }


def after_tax(
    frames: list[tuple[date, pd.DataFrame]],
    targets: list[list[str]],
    average: list[float],
    req: BacktestRequest,
) -> dict[str, Any]:
    ever = sorted({s for t in targets for s in t})
    close = pd.DataFrame([f["close"].reindex(ever) for _, f in frames], index=range(len(frames)))
    return comparison(
        [d for d, _ in frames],
        close,
        targets,
        average,
        amount=req.amount,
        cost=req.cost_pct_per_trade_side / 100,
    )


def reading(n: int, t: float | None) -> str:
    if n < 24 or t is None:
        return "Too few months with picks to conclude anything."
    if t >= 3:
        return "The picks beat the universe by more than luck easily explains. The caveats still apply."
    if t <= -3:
        return "The picks did worse than the universe by more than luck easily explains."
    return "The difference is small enough to be luck. Treat the strategy as unproven."
