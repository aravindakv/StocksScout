import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    max_width_rank: float = Field(
        default=10.0,
        gt=0,
        le=100,
        description="band width within the lowest this-many percent of 126 sessions",
    )


@strategy(
    id="bollinger_squeeze",
    name="Bollinger squeeze",
    idea=(
        "The Bollinger bands are narrower than almost any time in the past six months. A quiet stretch "
        "often ends in a large move."
    ),
    risk="The squeeze says nothing about the direction of the move.",
    params=P,
    rank_by="bb_width_rank_126d",
    descending=False,
    evidence=("close", "bb_width", "bb_width_rank_126d", "pct_from_sma50", "atr_pct"),
    keywords=(
        "squeeze",
        "bollinger",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return f["bb_width_rank_126d"] <= p.max_width_rank
