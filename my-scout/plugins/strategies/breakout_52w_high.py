import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    max_below_high_pct: float = Field(
        default=3.0, ge=0, le=30, description="at most this far under the 52-week high"
    )
    min_vol_ratio: float = Field(default=1.5, ge=0, le=20, description="volume against its 20-day average")


@strategy(
    id="breakout_52w_high",
    name="Near the 52-week high on volume",
    idea="Stocks at or close to their highest price of the year, with more volume than usual.",
    risk="False breakouts are common, and buying near a high leaves little room for a stop.",
    params=P,
    rank_by="vol_ratio_20d",
    descending=True,
    evidence=("close", "high_52w", "pct_from_52w_high", "vol_ratio_20d", "ret_21d"),
    keywords=(
        "52.?week high",
        "year(ly)? high",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return (f["pct_from_52w_high"] >= -p.max_below_high_pct) & (f["vol_ratio_20d"] >= p.min_vol_ratio)
