import pandas as pd
from pydantic import Field
from scout_sdk import Params, strategy


class P(Params):
    min_score: float = Field(
        default=7.0, ge=0, le=9, description="at least this many of the nine checks passed"
    )
    max_price_to_book: float = Field(default=100.0, gt=0, le=1000, description="leaves out dearer stocks")


@strategy(
    id="piotroski_f_score",
    name="Piotroski F-score",
    idea=(
        "Companies whose finances are improving: at least 7 of 9 checks on profit, cash, debt and efficiency. "
        "Banks, lenders and insurers are left out. The cheapest against book value come first."
    ),
    risk="The accounts are months old, and they can be managed. Import new figures after each results season.",
    params=P,
    rank_by="acc_price_to_book",
    descending=False,
    evidence=("close", "acc_piotroski", "acc_price_to_book", "acc_is_financial"),
    keywords=("piotroski", r"\bf.?score\b", r"improving (finances|accounts|fundamentals)"),
)
def screen(f: pd.DataFrame, p: P) -> pd.Series:
    price_to_book = f["acc_price_to_book"]
    return (
        (f["acc_piotroski"] >= p.min_score)
        & (f["acc_is_financial"] == 0)
        & (price_to_book > 0)
        & (price_to_book <= p.max_price_to_book)
    )
