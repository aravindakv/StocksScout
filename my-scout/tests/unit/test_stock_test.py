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


def test_tax_is_shown_beside_the_result():
    r = run(market(60, drift=3), amount=100_000)
    s = r["stocks"][0]
    assert (
        s["hold_after_tax_pct"] < s["hold_total_pct"] and s["rule_after_tax_pct"] <= s["rule_total_pct"] + 0.1
    )
    gain = 100_000 * s["hold_total_pct"] / 100
    assert s["hold_tax"] == pytest.approx((gain - 125_000) * 0.125, rel=0.02)  # one sale, after five years
    assert "12.5%" in r["tax_rules"] and r["amount"] == 100_000
