import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    min_sessions_below: int = Field(
        default=20,
        ge=1,
        le=1000,
        description="closed below the 200-day average for at least this many sessions in a row",
    )
    min_below_ath_pct: float = Field(
        default=20.0, ge=0, le=99, description="at least this far under the all-time high"
    )
    max_below_ath_pct: float = Field(default=60.0, ge=0, le=100, description="leaves out collapsed stocks")


@strategy(
    id="below_200dma_and_ath",
    name="Below the 200-day average and the all-time high",
    idea=(
        "Stocks that have not closed above their 200-day average for a while and still trade well under "
        "their all-time high."
    ),
    risk=(
        "Most stocks in this list are there for a reason. Cheap against the past is not cheap against the "
        "business."
    ),
    params=P,
    rank_by="pct_from_ath",
    descending=True,
    evidence=("close", "sma200", "pct_from_sma200", "sessions_below_sma200", "ath", "pct_from_ath"),
    keywords=(
        "200",
        "all.?time high",
        r"\bath\b",
        "below",
        "beaten",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    # A close below the 200-day average is always below the all-time high as well, because an
    # average cannot exceed the highest price. The distance from the high is what adds information.
    return (f["sessions_below_sma200"] >= p.min_sessions_below) & f["pct_from_ath"].between(
        -p.max_below_ath_pct, -p.min_below_ath_pct
    )
