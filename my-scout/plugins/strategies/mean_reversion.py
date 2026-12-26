import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    max_zscore: float = Field(
        default=-2.0, ge=-10, le=0, description="standard deviations from the 20-day average"
    )


@strategy(
    id="mean_reversion",
    name="Stretched below the 20-day average",
    idea=(
        "The close is unusually far below its 20-day average, in a stock that is still in a long-term "
        "uptrend."
    ),
    risk="A stock can stay stretched, and a real change in the business looks the same at first.",
    params=P,
    rank_by="zscore_20d",
    descending=False,
    evidence=("close", "sma20", "zscore_20d", "rsi14", "pct_from_sma200"),
    keywords=(
        "revert",
        "reversion",
        "stretched",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return (f["zscore_20d"] <= p.max_zscore) & (f["close"] > f["sma200"])
