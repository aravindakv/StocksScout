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
