import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    max_atr_pct: float = Field(
        default=6.0, gt=0, le=50, description="leaves out stocks that swing more than this per day"
    )


@strategy(
    id="donchian_breakout",
    name="20-day channel breakout",
    idea=(
        "The close is above the highest high of the previous 20 sessions, in a stock that is already "
        "trending up."
    ),
    risk="It wins on a few large trends and loses often in between.",
    params=P,
    rank_by="ret_21d",
    descending=True,
    evidence=("close", "donchian_high_20d", "atr_pct", "pct_from_sma200", "ret_21d"),
    keywords=(
        "donchian",
        "channel",
        "breakout",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return (
        (f["close"] > f["donchian_high_20d"]) & (f["close"] > f["sma200"]) & (f["atr_pct"] <= p.max_atr_pct)
    )
