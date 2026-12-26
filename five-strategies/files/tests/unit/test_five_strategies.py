"""The five added strategies, each checked against figures worked out independently of the code."""

import numpy as np
import pandas as pd
import pytest
from scout.collector.accounts import from_screen
from scout.common.contracts import Accounts, BacktestRequest
from scout.common.extra_fields import TODAY_FIELDS
from scout.screener import today
from scout.screener.backtest import backtest
from scout.screener.engine import Part, Recipe, fields_used, select
from scout_sdk.account_fields import derive, is_financial
from scout_sdk.fields import compute_features
from tests.helpers import catalogue, cross_section, pick
from tests.samples import candles, demo_frames

ALL = catalogue().strategies
SCRIPTS = {s.name: s.compute for s in catalogue().scripts}
NEW = ("market_regime", "vol_adjusted_momentum", "piotroski_f_score", "value_composite", "high_52w_rank")


def stocks(**columns) -> pd.DataFrame:
    """Stocks A, B, C ... that are liquid and old enough, with the given columns."""
    n = len(next(iter(columns.values())))
    f = pd.DataFrame(columns, index=list("ABCDEFGHIJKLMNOPQRST"[:n]))
    if "close" not in f:
        f["close"] = 100.0
    return f.assign(turnover_cr_20d=100.0, history_sessions=500.0)


def test_all_five_are_active():
    assert set(NEW) <= ALL.keys()


# ---------- volatility-adjusted momentum ----------
def test_momentum_score_by_hand():
    c = candles(100 * np.exp(np.cumsum(np.random.default_rng(3).normal(0.001, 0.02, 400))))
    p = c["close"].to_numpy()
    daily = np.std(p[-251:] / p[-252:-1] - 1, ddof=1)
    half = (p[-22] / p[-127] - 1) / (daily * np.sqrt(105))
    year = (p[-22] / p[-252] - 1) / (daily * np.sqrt(230))
    assert SCRIPTS["mom_vol_adj"](c).iloc[-1] == pytest.approx((half + year) / 2)


def test_a_steady_climber_beats_a_stock_that_swings():
    days, wave = np.arange(300), np.where(np.arange(300) % 2, 0.05, -0.05)
    steady, wild = candles(100 * 1.001**days * (1 + wave / 50)), candles(100 * 1.001**days * (1 + wave))
    assert SCRIPTS["mom_vol_adj"](steady).iloc[-1] > 5 * SCRIPTS["mom_vol_adj"](wild).iloc[-1] > 0


def test_a_stock_with_the_minimum_history_gets_a_score():
    c = candles(100 * np.exp(np.cumsum(np.random.default_rng(1).normal(0, 0.01, 252))))
    assert SCRIPTS["mom_vol_adj"](c).notna().iloc[-1]


# ---------- market filter ----------
def test_the_fund_decides_if_it_is_there():
    f = stocks(pct_from_sma200=[-9.0, -5.0, 3.0]).rename(index={"C": "NIFTYBEES"})
    assert set(pick(ALL["market_regime"], f).matched.index) == {"A", "B"}
    f.loc["NIFTYBEES", "pct_from_sma200"] = -0.1
    f.loc[["A", "B"], "pct_from_sma200"] = 20.0
    assert pick(ALL["market_regime"], f).matched.empty
    assert len(pick(ALL["market_regime"], f, params={"min_index_above_pct": -1}).matched) == 2


def test_without_the_fund_the_share_of_rising_stocks_decides():
    assert len(pick(ALL["market_regime"], stocks(pct_from_sma200=[1.0, 2.0, -1.0, np.nan])).matched) == 4
    assert pick(ALL["market_regime"], stocks(pct_from_sma200=[1.0, -2.0, -1.0, np.nan])).matched.empty


def test_a_weak_market_stops_a_combination():
    f = cross_section(demo_frames())
    both = Recipe((Part(ALL["momentum_12_1"], {}), Part(ALL["market_regime"], {}, 0.1)), need=2)
    f["pct_from_sma200"] = 5.0
    assert set(select(both, f, min_turnover_cr=0).matched.index) == set(
        pick(ALL["momentum_12_1"], f).matched.index
    )
    f["pct_from_sma200"] = -5.0
    assert select(both, f, min_turnover_cr=0).matched.empty


# ---------- F-score ----------
def test_f_score_leaves_out_lenders_and_ranks_by_book_value():
    f = stocks(
        acc_piotroski=[9.0, 7, 6, 8, 8], acc_price_to_book=[4.0, 2, 1, 0.5, -1], acc_is_financial=[0.0, 0, 0, 1, 0],
        close=[1.0] * 5,
    )  # fmt: skip
    assert list(pick(ALL["piotroski_f_score"], f).matched.index) == ["B", "A"]


@pytest.mark.parametrize(
    ("industry", "expected"),
    [("Private Sector Bank", True), ("Non Banking Financial Company (NBFC)", True), ("Life Insurance", True),
     ("Finance", True), ("Computers - Software", False), ("Riverbank Tiles", False), ("", False), (None, False)],
)  # fmt: skip
def test_which_industries_count_as_financial(industry, expected):
    assert is_financial(industry) is expected


# ---------- value ----------
def test_value_score_by_hand():
    f = derive(
        stocks(
            close=[100.0] * 4, acc_pe=[10.0, 20, 40, np.nan], acc_price_to_book=[1.0, 4, 2, 0.1],
            acc_price_to_sales=[3.0, 1, 2, 0.1], acc_dividend_yield_pct=[1.0, 2, 3, 9],
        )
    )  # fmt: skip
    # Company D makes a loss, so it has no score, but it takes part in the ranks of the other measures.
    assert f["acc_value_score"].iloc[0] == pytest.approx(np.mean([3 / 3, 3 / 4, 1 / 4, 1 / 4]) * 100)
    assert f["acc_value_score"].iloc[1] == pytest.approx(np.mean([2 / 3, 1 / 4, 3 / 4, 2 / 4]) * 100)
    assert np.isnan(f["acc_value_score"].iloc[3])


def test_value_keeps_the_cheapest_fifth():
    f = derive(stocks(close=[1.0] * 20, **dict.fromkeys(
        ("acc_pe", "acc_price_to_book", "acc_price_to_sales"), np.arange(1.0, 21)), acc_dividend_yield_pct=[1.0] * 20))  # fmt: skip
    assert list(pick(ALL["value_composite"], f).matched.index) == list("ABCD")


# ---------- 52-week-high ranking ----------
def test_the_fifth_closest_to_the_high_by_hand():
    c = {
        s: compute_features(candles([50.0] * 100 + [100.0] + [last] * 199))
        for s, last in zip("ABCDEFGHIJ", range(50, 100, 5), strict=True)
    }
    f = cross_section(c)
    assert f["pct_from_52w_high"].tolist() == pytest.approx([p - 100 for p in range(50, 100, 5)])
    assert list(pick(ALL["high_52w_rank"], f).matched.index) == ["J", "I"]
    assert list(pick(ALL["high_52w_rank"], f, params={"top_percent": 10}).matched.index) == ["J"]


def test_a_high_older_than_a_year_does_not_count():
    old = compute_features(candles([200.0] + [100.0] * 260))
    assert old["pct_from_52w_high"].iloc[-1] == 0


def test_a_stock_without_a_year_of_prices_is_never_picked():
    f = stocks(
        pct_from_52w_high=[-1.0, -30, np.nan],
        high_52w=[1.0] * 3,
        mom_12_1=[1.0] * 3,
        volatility_63d=[1.0] * 3,
    )
    assert list(pick(ALL["high_52w_rank"], f, params={"top_percent": 100}).matched.index) == ["A", "B"]


# ---------- from the file to the list ----------
def test_a_screener_file_reaches_the_strategies(tmp_path):
    path = tmp_path / "all.csv"
    path.write_text(
        "Name,BSE Code,NSE Code,Industry Group,Industry,Current Price,Price to Earning,Piotroski score,Price to book value,"
        "Price to Sales,Dividend yield\n"
        "One,1,AAA,Chemicals,Dyes,100,12,8,1.5,0.9,2\n"
        "Two,2,BBB,Banks,Private Sector Bank,100,9,9,1.1,2,1\n",
        encoding="utf-8",
    )
    items, skipped = from_screen(path)
    assert skipped == [] and [i["data"].get("acc_is_financial") for i in items] == [None, 1.0]
    for item in items:
        Accounts(**item)
    f = pd.DataFrame({"close": 100.0, "sma200": 90.0, "high_52w": 110.0}, index=["AAA", "BBB", "CCC"])
    f = today.join(f.assign(turnover_cr_20d=100.0, history_sessions=500.0), {"quotes": [], "accounts": items})
    assert f["acc_is_financial"].tolist()[:2] == [0, 1] and np.isnan(f.loc["CCC", "acc_is_financial"])
    assert list(pick(ALL["piotroski_f_score"], f).matched.index) == ["AAA"]


# ---------- backtest ----------
def test_only_the_price_strategies_can_be_tested_on_the_past():
    of_today = {i for i in NEW if fields_used(Recipe((Part(ALL[i], {}),))) & TODAY_FIELDS.keys()}
    assert of_today == {"piotroski_f_score", "value_composite"}


@pytest.mark.parametrize("sid", ["vol_adjusted_momentum", "high_52w_rank", "market_regime"])
def test_the_price_strategies_run_in_the_backtest(sid):
    frames = demo_frames(30, extra=catalogue().scripts)
    dates = next(iter(frames.values())).index
    days = [(dates[-1 - back].date(), cross_section(frames, back)) for back in range(420, 0, -21)]
    r = backtest(Recipe((Part(ALL[sid], {}),)), days, BacktestRequest(strategy_id=sid, min_turnover_cr=0))
    assert r["months"] > 12
