"""Invented prices for tests. Needs nothing but the kit."""

from datetime import date

import numpy as np
import pandas as pd

from scout_sdk.fields import compute_features
from scout_sdk.sample import candle_frame, demo_universe

END = date(2026, 12, 18)


def candles(close, *, volume=1_000_000.0, spread=0.0) -> pd.DataFrame:
    close = np.asarray(close, dtype=float)
    index = pd.bdate_range(end=END, periods=len(close))
    return pd.DataFrame(
        {
            "open": close,
            "high": close * (1 + spread),
            "low": close * (1 - spread),
            "close": close,
            "volume": volume,
        },
        index=index,
    )


def demo_frames(count=60, sessions=900) -> dict[str, pd.DataFrame]:
    return {s: compute_features(candle_frame(rows)) for s, _, _, rows in demo_universe(END, count, sessions)}
