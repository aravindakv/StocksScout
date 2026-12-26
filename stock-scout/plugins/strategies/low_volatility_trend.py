import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    calmest_percent: float = Field(
        default=30.0, gt=0, le=100, description="keep this share of the universe with the lowest volatility"
    )


@strategy(
    id="low_volatility_trend",
    name="Calm uptrend",
    idea="Stocks in the calmest part of the universe that still trade above a rising 200-day average.",
    risk="These stocks lag badly in strong rallies, and calm periods end without warning.",
    params=P,
    rank_by="volatility_63d",
    descending=False,
    evidence=("close", "volatility_63d", "sma200_slope_20d", "pct_from_sma200", "ret_252d"),
    keywords=(
        "calm",
        r"low.?volatil\w*",
        "stable",
        "defensive",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    calm = f["volatility_63d"] <= f["volatility_63d"].quantile(p.calmest_percent / 100)
    return calm & (f["close"] > f["sma200"]) & (f["sma200_slope_20d"] > 0)
