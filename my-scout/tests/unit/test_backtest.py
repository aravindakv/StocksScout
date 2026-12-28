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


def test_the_tax_follows_the_picks():
    """New picks every month, so everything is sold within a year. With an edge there is a gain to tax."""
    frames = market(60, edge=2.0)
    recipe = Recipe((Part(LOW_RSI, {}),))
    r = backtest(recipe, frames, BacktestRequest(strategy_id="custom_x", limit=40, amount=100_000))
    t = r["after_tax"]
    assert t["before"]["value"] > t["after"]["value"] > 100_000 and t["tax"] > 0 and t["sold_short_pct"] > 90
    assert t["amount"] == 100_000 and {"year", "short", "long", "tax"} == set(t["years"][0])
    assert t["held"]["after"]["value"] <= t["held"]["before"]["value"]
