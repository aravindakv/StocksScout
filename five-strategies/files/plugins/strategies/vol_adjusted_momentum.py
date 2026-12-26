import pandas as pd
from pydantic import Field
from scout_sdk import Params, strategy


class P(Params):
    top_percent: float = Field(default=10.0, gt=0, le=100, description="keep this share of the universe")
    min_score: float = Field(default=0.0, ge=-10, le=10, description="and only if the score is above this")


@strategy(
    id="vol_adjusted_momentum",
    name="Volatility-adjusted momentum",
    idea=(
        "Stocks that rose most over 6 and 12 months for the amount they swing. It prefers steady climbers "
        "to stocks that jumped once. The latest month is ignored."
    ),
    risk=(
        "Still momentum: it can crash when the market turns. It finds many of the same stocks as "
        "12-1 momentum, so use one of the two."
    ),
    params=P,
    rank_by="mom_vol_adj",
    descending=True,
    evidence=("close", "mom_vol_adj", "mom_12_1", "volatility_63d", "pct_from_sma200"),
    keywords=(r"(volatility|risk).?adjusted", r"steady (climb|ris)\w*"),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    cutoff = f["mom_vol_adj"].quantile(1 - p.top_percent / 100)
    return (f["mom_vol_adj"] >= cutoff) & (f["mom_vol_adj"] > p.min_score)
