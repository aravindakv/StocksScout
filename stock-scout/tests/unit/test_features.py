import numpy as np
import pandas as pd
import pytest

from scout_sdk.fields import FIELDS, compute_features, snapshot_rows
from tests.samples import candles, demo_frames


def last(close, **kw) -> pd.Series:
    return compute_features(candles(close, **kw)).iloc[-1]


def test_simple_values_by_hand():
    f = last(range(1, 301))
    assert f["sma20"] == pytest.approx(np.mean(range(281, 301)))
    assert f["sma200"] == pytest.approx(np.mean(range(101, 301)))
    assert f["ath"] == 300 and f["pct_from_ath"] == 0 and f["sessions_since_ath"] == 0
    assert f["rsi14"] == pytest.approx(100)  # it only ever rose
    assert f["ret_5d"] == pytest.approx((300 / 295 - 1) * 100)
    assert f["mom_12_1"] == pytest.approx((279 / 48 - 1) * 100)
    assert f["turnover_cr_20d"] == pytest.approx(np.mean(range(281, 301)) * 1_000_000 / 1e7)


def test_sessions_below_sma200_counts_the_current_streak_only():
    f = compute_features(candles([100] * 250 + [90] * 3 + [130] + [80] * 7))
    assert f["sessions_below_sma200"].iloc[-1] == 7
    assert f["sessions_above_sma200"].iloc[-8] == 1


def test_golden_cross_is_dated_correctly():
    f = compute_features(candles([100] * 210 + [90] * 60 + [140] * 60))
    crossed = (f["sma50"] > f["sma200"]) & (f["sma50"].shift(1) <= f["sma200"].shift(1))
    day = np.flatnonzero(crossed.to_numpy())[-1]
    assert f["sessions_since_golden_cross"].iloc[-1] == len(f) - 1 - day


def test_rsi_matches_a_direct_wilder_loop():
    close = np.random.default_rng(1).normal(0, 1, 200).cumsum() + 500
    d = np.diff(close)
    gain, loss = max(d[0], 0), max(-d[0], 0)
    for x in d[1:]:
        gain, loss = (gain * 13 + max(x, 0)) / 14, (loss * 13 + max(-x, 0)) / 14
    assert last(close)["rsi14"] == pytest.approx(100 - 100 / (1 + gain / loss))


@pytest.mark.parametrize("cut", [260, 400, 777])
def test_no_look_ahead(cut):
    """Features of day t must not change when later candles arrive. This test guards every backtest."""
    close = 100 * np.exp(np.random.default_rng(7).normal(0, 0.02, 900).cumsum())
    data = candles(close, spread=0.01)
    whole, prefix = compute_features(data), compute_features(data.iloc[:cut])
    pd.testing.assert_series_equal(whole.iloc[cut - 1], prefix.iloc[-1])


def test_short_history_gives_nan_not_numbers():
    f = last(range(1, 101))
    assert np.isnan(f["sma200"]) and np.isnan(f["sessions_below_sma200"]) and np.isnan(f["high_52w"])


def test_flat_price_and_zero_volume_do_not_produce_infinity():
    f = compute_features(candles([100] * 300, volume=0))
    assert not np.isinf(f.to_numpy()).any()


def test_a_close_below_sma200_is_always_below_the_all_time_high():
    """Why strategy 1 asks for a distance from the high: 'below the high' alone would add nothing."""
    for f in demo_frames(20).values():
        below = f[f["sessions_below_sma200"] > 0]
        assert (below["pct_from_ath"] < 0).all()


def test_snapshots_keep_recent_days_and_week_ends():
    rows = snapshot_rows(compute_features(candles(range(1, 1001))))
    assert list(rows.columns) == list(FIELDS)
    assert rows.index.is_unique and rows.index.is_monotonic_increasing
    assert len(rows) == pytest.approx(1000 / 5 + 5, abs=2)
