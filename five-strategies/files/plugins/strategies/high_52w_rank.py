import pandas as pd
from pydantic import Field
from scout_sdk import Params, strategy


class P(Params):
    top_percent: float = Field(default=20.0, gt=0, le=100, description="keep this share of the universe")


@strategy(
    id="high_52w_rank",
    name="52-week-high ranking",
    idea=(
        "The stocks closest to their highest price of the past year, compared with all others. A slow "
        "ranking to hold for months, unlike “Near the 52-week high on volume”, which waits for one busy day."
    ),
    risk=(
        "It lags in sharp rebounds, when beaten-down stocks lead. In a falling market the closest stocks can "
        "still be far below their high. It finds many of the same stocks as momentum, so use one of the two."
    ),
    params=P,
    rank_by="pct_from_52w_high",
    descending=True,
    evidence=("close", "pct_from_52w_high", "high_52w", "mom_12_1", "volatility_63d"),
    keywords=(r"52.?week.?high rank\w*", r"(closest|nearest) to (the|their) high"),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    distance = f["pct_from_52w_high"]  # 0 at the high, negative below it
    return distance >= distance.quantile(1 - p.top_percent / 100)
