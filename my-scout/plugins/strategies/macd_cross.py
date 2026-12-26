import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    within_sessions: int = Field(
        default=3, ge=0, le=30, description="the cross happened within this many sessions"
    )


@strategy(
    id="macd_cross",
    name="Bullish MACD cross",
    idea="MACD crossed above its signal line recently, in a stock above its 50-day average.",
    risk="MACD gives many signals, and a large share of them are noise.",
    params=P,
    rank_by="sessions_since_macd_cross",
    descending=False,
    evidence=("close", "macd", "macd_signal", "sessions_since_macd_cross", "pct_from_sma50"),
    keywords=("macd",),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    recent = f["sessions_since_macd_cross"] <= p.within_sessions
    return recent & (f["macd"] > f["macd_signal"]) & (f["close"] > f["sma50"])
