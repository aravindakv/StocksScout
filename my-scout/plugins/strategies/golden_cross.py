import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    within_sessions: int = Field(
        default=20, ge=0, le=120, description="the cross happened within this many sessions"
    )


@strategy(
    id="golden_cross",
    name="Golden cross",
    idea="The 50-day average crossed above the 200-day average recently, and the price holds above both.",
    risk="The averages lag. By the time they cross, much of the move may be over.",
    params=P,
    rank_by="sessions_since_golden_cross",
    descending=False,
    evidence=("close", "sma50", "sma200", "sessions_since_golden_cross", "pct_from_sma50"),
    keywords=("golden cross",),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    recent = f["sessions_since_golden_cross"] <= p.within_sessions
    return recent & (f["sma50"] > f["sma200"]) & (f["close"] > f["sma50"])
