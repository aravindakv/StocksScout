"""Company figures that come from files you import, and two that are calculated from them.

They live in the kit so that the gate knows them: a strategy may rank by them and show them. Only
today's value exists, so the backtest refuses every strategy that uses one.
"""

import re

import numpy as np
import pandas as pd

ACCOUNT_FIELDS = {
    "acc_market_cap_cr": "Market value of the company, ₹ crore",
    "acc_pe": "Price divided by the profit per share of the last 12 months",
    "acc_roe_pct": "Return on equity, %",
    "acc_roce_pct": "Return on capital employed, %",
    "acc_debt_to_equity": "Borrowings divided by the owners' capital",
    "acc_interest_cover": "Profit before interest and tax divided by interest",
    "acc_sales_growth_3y_pct": "Growth of sales a year over 3 years, %",
    "acc_profit_growth_3y_pct": "Growth of profit a year over 3 years, %",
    "acc_sales_growth_yoy_pct": "Sales of the latest quarter against the same quarter a year ago, %",
    "acc_profit_growth_yoy_pct": "Profit of the latest quarter against the same quarter a year ago, %",
    "acc_dividend_yield_pct": "Dividend of a year against the price, %",
    "acc_promoter_pct": "Share of the company that the founders hold, %",
    "acc_pledged_pct": "Share of the founders' holding that is pledged for loans, %",
    "acc_piotroski": "Piotroski F-score: how many of nine checks on improving finances are passed, 0 to 9",
    "acc_price_to_book": "Price divided by the owners' capital per share",
    "acc_price_to_sales": "Market value divided by the sales of 12 months",
    # Calculated by derive(), never imported as such. The first one is also set by the importer.
    "acc_is_financial": "1 for banks, lenders and insurers, 0 for other companies",
    "acc_value_score": "Cheapness from 0 to 100: average rank of profit, book value, sales and dividend against the price",
}

# The name on Screener.in, in small letters -> our name. The importer knows the older ones already.
NEW_COLUMNS = {
    "piotroski score": "acc_piotroski",
    "price to book value": "acc_price_to_book",
    "price to sales": "acc_price_to_sales",
}

FINANCIAL = re.compile(r"\bbank|financ|\bnbfc|insur|capital market|broking|asset manage", re.I)


def is_financial(*industry: str | None) -> bool:
    return any(FINANCIAL.search(text) for text in industry if text)


def derive(f: pd.DataFrame) -> pd.DataFrame:
    """A copy with the two calculated columns filled in. What cannot be calculated stays empty."""

    def column(name: str) -> pd.Series:
        return f[name].astype(float) if name in f.columns else pd.Series(np.nan, index=f.index)

    known = pd.concat([column(n) for n in ACCOUNT_FIELDS], axis=1).notna().any(axis=1)

    def rank_of_cheapness(ratio: str) -> pd.Series:
        price_to = column(ratio)
        return (1 / price_to.where(price_to > 0)).rank(pct=True)  # negative or zero means nothing here

    earnings = rank_of_cheapness("acc_pe")
    ranks = pd.concat(
        [
            earnings,
            rank_of_cheapness("acc_price_to_book"),
            rank_of_cheapness("acc_price_to_sales"),
            column("acc_dividend_yield_pct").rank(pct=True),
        ],
        axis=1,
    )
    enough = earnings.notna() & (ranks.notna().sum(axis=1) >= 3)  # a company at a loss gets no score
    return f.assign(
        acc_is_financial=column("acc_is_financial").fillna(0.0).where(known),
        acc_value_score=(ranks.mean(axis=1) * 100).where(enough),
    )


def with_sample_accounts(f: pd.DataFrame) -> pd.DataFrame:
    """Invented figures, the same on every run, so that the gate and the tests can try a strategy."""
    if f.empty:
        return derive(f.assign(**dict.fromkeys(ACCOUNT_FIELDS, np.nan)))
    rng, n = np.random.default_rng(7), len(f)
    made_up = {
        "acc_market_cap_cr": rng.lognormal(9, 1.2, n),
        "acc_pe": np.where(rng.random(n) < 0.1, np.nan, rng.lognormal(3.2, 0.6, n)),
        "acc_roe_pct": rng.normal(15, 8, n),
        "acc_roce_pct": rng.normal(17, 9, n),
        "acc_debt_to_equity": rng.exponential(0.6, n),
        "acc_interest_cover": rng.lognormal(1.8, 1, n),
        "acc_sales_growth_3y_pct": rng.normal(12, 10, n),
        "acc_profit_growth_3y_pct": rng.normal(12, 20, n),
        "acc_sales_growth_yoy_pct": rng.normal(10, 15, n),
        "acc_profit_growth_yoy_pct": rng.normal(10, 40, n),
        "acc_dividend_yield_pct": np.where(rng.random(n) < 0.2, 0, rng.exponential(1.2, n)),
        "acc_promoter_pct": rng.uniform(20, 75, n),
        "acc_pledged_pct": np.where(rng.random(n) < 0.8, 0, rng.uniform(1, 60, n)),
        "acc_piotroski": rng.integers(1, 10, n).astype(float),
        "acc_price_to_book": rng.lognormal(1.1, 0.7, n),
        "acc_price_to_sales": rng.lognormal(0.9, 0.8, n),
        "acc_is_financial": (rng.random(n) < 0.15).astype(float),
    }
    return derive(f.assign(**made_up))
