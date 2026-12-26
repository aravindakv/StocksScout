import pandas as pd

from scout_sdk import field


@field("up_days_ratio_20d", "Share of the last 20 sessions that closed higher than the day before, 0 to 1")
def compute(c: pd.DataFrame) -> pd.Series:
    return (c["close"].diff() > 0).where(c["close"].diff().notna()).astype(float).rolling(20).mean()
