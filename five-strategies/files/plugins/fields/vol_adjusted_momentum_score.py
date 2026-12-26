import numpy as np
import pandas as pd
from scout_sdk import field

MONTH, HALF_YEAR, YEAR = 21, 126, 252


@field(
    "mom_vol_adj",
    "Average of the 6-month and 12-month return, both without the latest month, each divided by the stock's "
    "usual swing over that time. Above 1 is a strong, steady rise",
)
def compute(c: pd.DataFrame) -> pd.Series:
    close = c["close"]
    daily = close.pct_change().rolling(YEAR - 1).std().replace(0, np.nan)

    def score(start: int) -> pd.Series:
        # Dividing by the square root of the time puts both periods on one scale, so they can be averaged.
        gain = close.shift(MONTH) / close.shift(start) - 1
        return gain / (daily * np.sqrt(start - MONTH))

    return (score(HALF_YEAR) + score(YEAR - 1)) / 2
