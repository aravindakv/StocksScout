import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    top_percent: float = Field(default=20.0, gt=0, le=100, description="keep this share of the universe")
    min_momentum_pct: float = Field(
        default=0.0, ge=-100, le=1000, description="and only if the return is above this"
    )


@strategy(
    id="momentum_12_1",
    name="12-1 momentum",
    idea="The strongest stocks over the past year, ignoring the latest month, which tends to reverse.",
    risk="Momentum is prone to sharp crashes when the market turns.",
    params=P,
    rank_by="mom_12_1",
    descending=True,
    evidence=("close", "mom_12_1", "ret_21d", "ret_252d", "volatility_63d"),
    keywords=(
        "momentum",
        "strongest",
        "winners",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    cutoff = f["mom_12_1"].quantile(1 - p.top_percent / 100)
    return (f["mom_12_1"] >= cutoff) & (f["mom_12_1"] > p.min_momentum_pct)
