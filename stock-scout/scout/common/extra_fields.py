"""Figures that exist only for today: live prices, and company accounts from files that you import.

They have no stored history. A backtest that used them would apply today's knowledge to the past, so
criteria with these fields work in screens and suggestions, and the backtest refuses them.
"""

LIVE_FIELDS = {
    "live_price": "Latest price today, ₹. Empty when the live program is not running",
    "live_change_pct": "Latest price against the previous close, %",
    "live_from_open_pct": "Latest price against today's opening price, %",
    "live_pct_from_sma200": "Latest price relative to the 200-day average, %",
    "live_pct_from_52w_high": "Latest price relative to the 52-week high, % (positive means a new high)",
}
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
}
TODAY_FIELDS = LIVE_FIELDS | ACCOUNT_FIELDS


def how_to_fill(field: str) -> str:
    if field in LIVE_FIELDS:
        return "start scripts/live.sh during market hours"
    if field in ACCOUNT_FIELDS:
        return "import company accounts with scripts/import.sh accounts FILE"
    return "run scripts/sync.sh --rebuild"
