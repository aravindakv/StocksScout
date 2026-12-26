import pandas as pd
from pydantic import Field
from scout_sdk import Params, strategy


class P(Params):
    cheapest_percent: float = Field(default=20.0, gt=0, le=100, description="keep this share of the universe")


@strategy(
    id="value_composite",
    name="Value composite",
    idea=(
        "Stocks that are cheap on several measures at once: profit, book value, sales and dividend against "
        "the price. Companies at a loss are left out."
    ),
    risk=(
        "Many cheap stocks deserve to be cheap, and value can lag for years. The list can also crowd into "
        "one or two industries. Pair it with the Piotroski F-score."
    ),
    params=P,
    rank_by="acc_value_score",
    descending=True,
    evidence=(
        "close", "acc_value_score", "acc_pe", "acc_price_to_book", "acc_price_to_sales", "acc_dividend_yield_pct",
    ),
    keywords=(r"\bvalue\b", r"\bcheap\w*", "undervalued"),
)  # fmt: skip
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    score = f["acc_value_score"]
    return score >= score.quantile(1 - p.cheapest_percent / 100)
