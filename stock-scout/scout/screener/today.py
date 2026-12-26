"""Joins live prices and company accounts to the stored figures of each stock."""

from typing import Any

import numpy as np
import pandas as pd

from scout.common.extra_fields import TODAY_FIELDS


def join(f: pd.DataFrame, body: dict[str, Any]) -> pd.DataFrame:
    """A copy of the frame with a column for every field of today. What is not known stays empty."""
    quotes = pd.DataFrame(body["quotes"], columns=["symbol", "price", "previous_close", "open"])
    quotes = quotes.set_index("symbol").astype(float).reindex(f.index)
    figures = pd.DataFrame({a["symbol"]: a["data"] for a in body["accounts"]}).T.reindex(f.index)
    price = quotes["price"]
    live = {
        "live_price": price,
        "live_change_pct": (price / quotes["previous_close"] - 1) * 100,
        "live_from_open_pct": (price / quotes["open"] - 1) * 100,
        "live_pct_from_sma200": (price / f["sma200"] - 1) * 100,
        "live_pct_from_52w_high": (price / f["high_52w"] - 1) * 100,
    }
    extra = pd.DataFrame(index=f.index)
    for name in TODAY_FIELDS:
        extra[name] = live[name] if name in live else figures.get(name, np.nan)
    return pd.concat([f, extra.astype(float)], axis=1)
