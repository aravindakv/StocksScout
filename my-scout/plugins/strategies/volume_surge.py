import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    min_vol_ratio: float = Field(default=2.5, gt=0, le=50, description="volume against its 20-day average")
    min_change_pct: float = Field(default=2.0, ge=0, le=20, description="rise on the day")


@strategy(
    id="volume_surge",
    name="Volume surge on an up day",
    idea="Volume far above normal on a day the price rose: something changed the market's mind.",
    risk="The surge may be a one-off block deal, or news that is already in the price.",
    params=P,
    rank_by="vol_ratio_20d",
    descending=True,
    evidence=("close", "change_pct", "vol_ratio_20d", "turnover_cr_20d", "pct_from_52w_high"),
    keywords=(
        "(high|unusual|heavy) volume",
        "volume surge",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return (f["vol_ratio_20d"] >= p.min_vol_ratio) & (f["change_pct"] >= p.min_change_pct)
