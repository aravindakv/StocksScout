import pandas as pd
from pydantic import Field

from scout_sdk import Params, strategy


class P(Params):
    max_rsi: float = Field(default=40.0, gt=0, lt=100, description="RSI at or below this")


@strategy(
    id="rsi_pullback",
    name="Pullback in an uptrend",
    idea="A stock above its rising 200-day average whose RSI has dropped: a dip inside a longer uptrend.",
    risk="Every downtrend starts as a dip in an uptrend.",
    params=P,
    rank_by="rsi14",
    descending=False,
    evidence=("close", "rsi14", "pct_from_sma200", "sma200_slope_20d", "ret_5d"),
    keywords=(
        "dip",
        "pullback",
        "oversold",
        r"\brsi\b",
    ),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    return (f["rsi14"] <= p.max_rsi) & (f["close"] > f["sma200"]) & (f["sma200_slope_20d"] > 0)
