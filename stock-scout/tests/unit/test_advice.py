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


def test_a_large_sector_is_named_only_to_the_owner():
    of = {"X": "Power", "OTHER": "Power"}
    r = advice.suggest(POLICY, frame(X=GOOD), held(), [], of)[0]
    assert (
        r["private"] == ["Power makes up 100% of your holdings already"] and r["private"][0] in r["against"]
    )
    assert (
        advice.suggest(POLICY, frame(X=GOOD), held(), [], {"X": "Power", "OTHER": "IT"})[0]["private"] == []
    )
