"""Following money through a backtest: small cases by hand, and rules that must always hold."""

from datetime import date

import numpy as np
import pandas as pd
import pytest

from scout.screener.stock_test import follow
from scout.screener.taxed import NO_TAX, comparison, follow_money


def ends(n, first=date(2024, 4, 30)):
    return [d.date() for d in pd.date_range(first, periods=n, freq="ME")]


def run(close, targets, *, days=None, amount=100_000, cost=0.0, **kw):
    f = pd.DataFrame(close)
    return follow_money(days or ends(len(f)), f, targets, amount=amount, cost=cost, **kw)


def test_a_quick_gain_pays_a_fifth():
    r = run({"A": [100, 150, 150]}, [["A"], [], []])
    assert (r["value"], r["tax"], r["sold_short_pct"]) == (140_000, 10_000, 100)
    assert r["years"] == [{"year": "2024-25", "short": 50_000, "long": 0, "tax": 10_000}]


def test_a_patient_gain_has_an_allowance():
    r = run({"A": np.linspace(100, 400, 14)}, [["A"]] * 14)
    assert r["sold_short_pct"] == 0 and r["tax"] == round((300_000 - 125_000) * 0.125)


def test_tax_in_april_comes_out_of_the_same_money():
    """Bought in January, sold in February with a gain of 100,000. The 20,000 are gone when April comes, so
    the second doubling starts from 180,000."""
    days = ends(6, date(2025, 1, 31))
    r = run(
        {"A": [100, 200, 200, 200, 200, 200], "B": [50, 50, 50, 50, 100, 100]},
        [["A"], [], [], ["B"], [], []],
        days=days,
    )
    assert [y["tax"] for y in r["years"]] == [20_000, 36_000] and r["value"] == 324_000


def test_a_stock_is_sold_to_pay_if_there_is_no_cash():
    days = ends(6, date(2025, 1, 31))
    r = run(
        {"A": [100, 200, 200, 200, 200, 200], "B": [50.0] * 6},
        [["A"], ["B"], ["B"], ["B"], ["B"], []],
        days=days,
    )
    assert r["value"] == 180_000 and r["years"][0]["tax"] == 20_000


def test_a_newcomer_gets_an_equal_part():
    r = run({"A": [100, 100, 100], "B": [10, 10, 20]}, [["A"], ["A", "B"], []], rules=NO_TAX)
    assert r["value"] == 150_000


def test_without_tax_it_equals_the_simple_calculation():
    rng = np.random.default_rng(3)
    close, hit = 100 * np.exp(np.cumsum(rng.normal(0, 0.08, 60))), rng.random(60) < 0.5
    money = run({"A": close}, [["A"] if h else [] for h in hit], cost=0.0015, rules=NO_TAX)
    assert money["total_pct"] == pytest.approx(follow(close, hit, 0.0015)["rule_total_pct"], abs=0.11)


def test_a_vanished_stock_is_sold_at_its_last_price():
    assert run({"A": [100, 120, np.nan]}, [["A"], ["A"], []], rules=NO_TAX)["value"] == 120_000


def test_tax_never_helps_and_waiting_helps():
    rng = np.random.default_rng(1)
    names = [f"S{i}" for i in range(12)]
    close = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0.012, 0.06, (72, 12)), axis=0)), columns=names)
    busy = [list(rng.choice(names, 4, replace=False)) for _ in range(72)]
    calm = [names[:4]] * 72
    average = list((close.shift(-1) / close - 1).mean(axis=1).iloc[:-1] * 100)
    a, b = (comparison(ends(72), close, t, average, amount=500_000, cost=0.0015) for t in (busy, calm))
    for x in (a, b, {"before": a["held"]["before"], "after": a["held"]["after"]}):
        assert x["after"]["value"] <= x["before"]["value"]
    assert a["sold_short_pct"] > 80 and b["sold_short_pct"] == 0
    assert (
        a["before"]["value"] - a["after"]["value"] >= a["tax"] * 0.9
    )  # the money that is gone also earns nothing
