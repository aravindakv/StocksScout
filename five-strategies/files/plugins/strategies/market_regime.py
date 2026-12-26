import pandas as pd
from pydantic import Field
from scout_sdk import Params, strategy

INDEX = "NIFTYBEES"  # an exchange-traded fund that follows the Nifty 50; add it to data/universe.csv


class P(Params):
    min_index_above_pct: float = Field(
        default=0.0,
        ge=-20,
        le=20,
        description="NIFTYBEES must be at least this far above its 200-day average, %",
    )
    min_breadth_pct: float = Field(
        default=50.0, ge=0, le=100,
        description="only used without NIFTYBEES: share of stocks that must be above their own 200-day average, %",
    )  # fmt: skip


@strategy(
    id="market_regime",
    name="Market filter (Nifty 200-day)",
    idea=(
        "A switch, not a stock picker: every stock passes while the market is above its 200-day average, "
        "and none while it is below. Combine it with other strategies and require all of them. "
        "The market is NIFTYBEES, or the share of rising stocks if NIFTYBEES is not in your list."
    ),
    risk="In a sideways market the switch turns on and off again and again. It limits falls more than it adds return.",
    params=P,
    rank_by="turnover_cr_20d",
    descending=True,
    evidence=("close", "pct_from_sma200", "turnover_cr_20d"),
    keywords=(r"market filter", r"\bregime\b", r"market (trend|direction)"),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    distance = f["pct_from_sma200"]
    if INDEX in f.index and pd.notna(distance[INDEX]):
        good = bool(distance[INDEX] >= p.min_index_above_pct)
    else:
        known = distance.dropna()
        good = bool(len(known)) and bool((known > 0).mean() * 100 >= p.min_breadth_pct)
    # The fund itself is the yardstick, not a pick.
    return pd.Series(good, index=f.index) & (f.index != INDEX)
