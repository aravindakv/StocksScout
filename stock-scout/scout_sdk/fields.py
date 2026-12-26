"""Turns daily candles into the fields that strategies filter on, and lets plug-ins add more.

Rules for this file:
  * Row t may use candles up to and including t, never later ones (tests enforce it).
  * Percentages are in percent: 5.0 means 5%.
  * A value without enough history is NaN, and a NaN never matches a criterion.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass

import numpy as np
import pandas as pd

# field name -> meaning. The API, the web page and the planner agent all read this table.
FIELDS: dict[str, str] = {
    "close": "Closing price, ₹",
    "change_pct": "Change from the previous close, %",
    "volume": "Shares traded",
    "turnover_cr_20d": "Average daily traded value over 20 sessions, ₹ crore",
    "vol_ratio_20d": "Volume divided by the average of the previous 20 sessions",
    "sma20": "20-day simple moving average",
    "sma50": "50-day simple moving average",
    "sma200": "200-day simple moving average",
    "pct_from_sma50": "Close relative to the 50-day average, %",
    "pct_from_sma200": "Close relative to the 200-day average, %",
    "sma200_slope_20d": "Change in the 200-day average over 20 sessions, %",
    "sessions_below_sma200": "Consecutive sessions closed below the 200-day average (0 if above)",
    "sessions_above_sma200": "Consecutive sessions closed at or above the 200-day average (0 if below)",
    "sessions_since_golden_cross": "Sessions since the 50-day average last crossed above the 200-day",
    "rsi14": "Relative strength index, 14 sessions (Wilder)",
    "macd": "MACD line (12, 26)",
    "macd_signal": "MACD signal line (9)",
    "sessions_since_macd_cross": "Sessions since MACD last crossed above its signal line",
    "atr_pct": "Average true range, 14 sessions, % of close",
    "bb_width": "Bollinger band width (20, 2), % of the 20-day average",
    "bb_width_rank_126d": "Percentile of the band width within the last 126 sessions, 0-100",
    "zscore_20d": "Distance of close from its 20-day average, in standard deviations",
    "donchian_high_20d": "Highest high of the previous 20 sessions",
    "high_52w": "Highest high of the last 252 sessions",
    "low_52w": "Lowest low of the last 252 sessions",
    "pct_from_52w_high": "Close relative to the 52-week high, % (0 or negative)",
    "pct_from_52w_low": "Close relative to the 52-week low, % (0 or positive)",
    "ath": "Highest high in the stored history",
    "pct_from_ath": "Close relative to the all-time high, % (0 or negative)",
    "sessions_since_ath": "Sessions since the all-time high was set",
    "ret_5d": "Return over 5 sessions, %",
    "ret_21d": "Return over 21 sessions, %",
    "ret_63d": "Return over 63 sessions, %",
    "ret_252d": "Return over 252 sessions, %",
    "mom_12_1": "Return from 252 to 21 sessions ago, %",
    "volatility_63d": "Annualised volatility of daily returns over 63 sessions, %",
    "history_sessions": "Number of candles stored for this stock",
}


@dataclass(frozen=True)
class FieldScript:
    """An extra field from a plug-in: one value per candle, calculated from the candles so far."""

    name: str
    meaning: str
    compute: Callable[[pd.DataFrame], pd.Series]


def field(name: str, meaning: str) -> Callable[[Callable[[pd.DataFrame], pd.Series]], FieldScript]:
    def wrap(fn: Callable[[pd.DataFrame], pd.Series]) -> FieldScript:
        return FieldScript(name, meaning, fn)

    return wrap


def _streak(condition: pd.Series) -> pd.Series:
    """Length of the current run of True, per row."""
    groups = (~condition).cumsum()
    return condition.astype(int).groupby(groups).cumsum()


def _since(event: pd.Series) -> pd.Series:
    """Sessions since the event was last True (0 on the day itself, NaN if it never was)."""
    position = pd.Series(np.arange(len(event), dtype=float), index=event.index)
    return position - position.where(event).ffill()


def _crossed_above(a: pd.Series, b: pd.Series) -> pd.Series:
    return (a > b) & (a.shift(1) <= b.shift(1))


def compute_features(c: pd.DataFrame, extra: Iterable[FieldScript] = ()) -> pd.DataFrame:
    """`c` has columns open, high, low, close, volume and an ascending date index."""
    close, high, low, volume = c["close"], c["high"], c["low"], c["volume"].astype(float)
    f = pd.DataFrame(index=c.index)

    f["close"] = close
    f["change_pct"] = close.pct_change() * 100
    f["volume"] = volume
    f["turnover_cr_20d"] = (close * volume).rolling(20).mean() / 1e7
    f["vol_ratio_20d"] = volume / volume.shift(1).rolling(20).mean().replace(0, np.nan)

    for n in (20, 50, 200):
        f[f"sma{n}"] = close.rolling(n).mean()
    f["pct_from_sma50"] = (close / f["sma50"] - 1) * 100
    f["pct_from_sma200"] = (close / f["sma200"] - 1) * 100
    f["sma200_slope_20d"] = (f["sma200"] / f["sma200"].shift(20) - 1) * 100
    known = f["sma200"].notna()
    f["sessions_below_sma200"] = _streak(close < f["sma200"]).where(known)
    f["sessions_above_sma200"] = _streak(close >= f["sma200"]).where(known)
    f["sessions_since_golden_cross"] = _since(_crossed_above(f["sma50"], f["sma200"]))

    change = close.diff()
    gain = change.clip(lower=0).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    loss = (-change.clip(upper=0)).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    f["rsi14"] = (100 * gain / (gain + loss).replace(0, np.nan)).where(gain.notna())

    fast = close.ewm(span=12, min_periods=26, adjust=False).mean()
    slow = close.ewm(span=26, min_periods=26, adjust=False).mean()
    f["macd"] = fast - slow
    f["macd_signal"] = f["macd"].ewm(span=9, min_periods=9, adjust=False).mean()
    f["sessions_since_macd_cross"] = _since(_crossed_above(f["macd"], f["macd_signal"]))

    previous = close.shift(1)
    true_range = pd.concat([high - low, (high - previous).abs(), (low - previous).abs()], axis=1).max(axis=1)
    f["atr_pct"] = true_range.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean() / close * 100
    std20 = close.rolling(20).std(ddof=0)
    f["bb_width"] = 4 * std20 / f["sma20"] * 100
    f["bb_width_rank_126d"] = f["bb_width"].rolling(126).rank(pct=True) * 100
    f["zscore_20d"] = (close - f["sma20"]) / std20.replace(0, np.nan)
    f["donchian_high_20d"] = high.shift(1).rolling(20).max()

    f["high_52w"] = high.rolling(252).max()
    f["low_52w"] = low.rolling(252).min()
    f["pct_from_52w_high"] = (close / f["high_52w"] - 1) * 100
    f["pct_from_52w_low"] = (close / f["low_52w"] - 1) * 100
    f["ath"] = high.cummax()
    f["pct_from_ath"] = (close / f["ath"] - 1) * 100
    f["sessions_since_ath"] = _since(high >= f["ath"])

    for n in (5, 21, 63, 252):
        f[f"ret_{n}d"] = (close / close.shift(n) - 1) * 100
    f["mom_12_1"] = (close.shift(21) / close.shift(252) - 1) * 100
    f["volatility_63d"] = close.pct_change().rolling(63).std() * np.sqrt(252) * 100
    f["history_sessions"] = np.arange(1, len(c) + 1, dtype=float)
    f = f[list(FIELDS)]
    for script in extra:
        f[script.name] = script.compute(c.copy()).astype(float)  # a copy: a script cannot alter the candles
    return f.replace([np.inf, -np.inf], np.nan)


def snapshot_rows(f: pd.DataFrame, *, daily: int = 5, weekly_years: int = 5) -> pd.DataFrame:
    """Rows worth storing: the last few sessions, plus the last session of every week for backtests."""
    recent = f.iloc[-daily:]
    cutoff = f.index[-1] - pd.DateOffset(years=weekly_years)
    old = f[f.index > cutoff]
    week = old.index.to_period("W")
    weekly = old[~week.duplicated(keep="last")]
    out = pd.concat([weekly, recent])
    return out[~out.index.duplicated()].sort_index()
