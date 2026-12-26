import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    within_sessions: int = Field(
        default=5, ge=1, le=60, description="crossed above within this many sessions"
    )
    min_vol_ratio: float = Field(default=1.0, ge=0, le=20, description="volume against its 20-day average")


@strategy(
    id="reclaim_200dma",
    name="Reclaimed the 200-day average",
    idea="Stocks that closed back above their 200-day average within the last few sessions.",
    risk="In a sideways market the price crosses the average again and again, and most crosses fail.",
    params=P,
    rank_by="vol_ratio_20d",
    descending=True,
    evidence=("close", "sma200", "pct_from_sma200", "sessions_above_sma200", "vol_ratio_20d"),
    keywords=(
        "reclaim",
        "back above",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return f["sessions_above_sma200"].between(1, p.within_sessions) & (f["vol_ratio_20d"] >= p.min_vol_ratio)
