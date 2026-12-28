"""What is left of a backtest after tax.

Average returns are not enough here, because the tax depends on rupees, on dates and on the financial
year. So an amount of money is really followed: every purchase is a lot with a date, a sale takes the
oldest lots, and in April the tax for the past year is paid out of the same money. On the last day
everything is sold, so that no tax is left waiting.

Today's rates are used for all years: the question is what the strategy would leave you from now on,
not what the tax would have been in 2021.
"""

from collections import deque
from collections.abc import Sequence
from datetime import date
from typing import Any

import pandas as pd

from scout.common.tax import (
    RULES,
    Books,
    Gains,
    Lot,
    TaxRules,
    gains_of,
    in_words,
    is_long,
    take,
    tax_year,
    year_name,
)

NO_TAX = TaxRules(short_pct=0, long_pct=0)


class Portfolio:
    def __init__(self, cash: float, cost: float, rules: TaxRules) -> None:
        self.cash, self.cost, self.rules = cash, cost, rules
        self.lots: dict[str, deque[Lot]] = {}
        self.books, self.year = Books(rules), Gains()
        self.sold = self.sold_short = 0.0  # value of all sales, and of those within twelve months

    def quantity(self, symbol: str) -> float:
        return sum(x.quantity for x in self.lots.get(symbol, ()))

    def value(self, price: dict[str, float]) -> float:
        return self.cash + sum(self.quantity(s) * price[s] for s in self.lots)

    def buy(self, symbol: str, money: float, price: float, day: date) -> None:
        money = min(money, self.cash)
        if money > 1e-6:
            self.cash -= money
            lot = Lot(day, money * (1 - self.cost) / price, price)
            self.lots.setdefault(symbol, deque()).append(lot)

    def sell(self, symbol: str, quantity: float, price: float, day: date) -> None:
        parts = take(self.lots[symbol], quantity)
        for lot in parts:
            g = gains_of([lot], price, day, self.rules)
            self.year = self.year.plus(g)
            self.sold += lot.quantity * price
            self.sold_short += lot.quantity * price if not is_long(lot.bought, day, self.rules) else 0.0
        self.cash += sum(x.quantity for x in parts) * price * (1 - self.cost)
        if not self.lots[symbol]:
            del self.lots[symbol]

    def close_year(self, year: int) -> dict[str, Any]:
        g, tax = self.year, self.books.settle(year, self.year)
        self.year = Gains()
        return {"year": year_name(year), "short": round(g.short), "long": round(g.long), "tax": round(tax)}

    def pay(self, tax: float, price: dict[str, float], day: date) -> None:
        """If there is not enough cash, the same part of every stock is sold for it."""
        if tax > self.cash and self.lots:
            stocks = self.value(price) - self.cash
            part = min(1.0, (tax - self.cash) / (stocks * (1 - self.cost)))
            for s in list(self.lots):
                self.sell(s, self.quantity(s) * part, price[s], day)
        self.cash -= tax


def follow_money(
    days: Sequence[date],
    close: pd.DataFrame,
    targets: Sequence[Sequence[str]],
    *,
    amount: float,
    cost: float,
    rules: TaxRules = RULES,
) -> dict[str, Any]:
    """`targets` says for each day which stocks to hold until the next one, all with the same weight."""
    p, years, last = Portfolio(amount, cost, rules), [], len(days) - 1
    prices = close.ffill()  # a stock that is not traded any more is sold at its last known price
    running = tax_year(days[0])
    for i, day in enumerate(days):
        price = {str(s): float(v) for s, v in prices.iloc[i].items() if pd.notna(v)}
        if tax_year(day) != running:
            years.append(p.close_year(running))
            p.pay(years[-1]["tax"], price, day)
            running = tax_year(day)
        wanted = [] if i == last else [s for s in targets[i] if s in price]
        for s in [s for s in p.lots if s not in wanted]:
            p.sell(s, p.quantity(s), price[s], day)
        new = [s for s in wanted if s not in p.lots]
        if not new:
            continue
        # A new stock gets an equal part of everything. If the sales did not bring enough for that,
        # the stocks above their part are cut back, and only by what is missing.
        part = p.value(price) / len(wanted)
        over = {s: p.quantity(s) * price[s] - part for s in p.lots}
        over = {s: v for s, v in over.items() if v > 0}
        if (missing := part * len(new) - p.cash) > 1e-6 and over:
            for s, v in over.items():
                p.sell(s, min(v, missing * v / sum(over.values())) / price[s], price[s], day)
        each = min(part, p.cash / len(new))
        for s in new:
            p.buy(s, each, price[s], day)
    years.append(p.close_year(running))
    p.cash -= years[-1]["tax"]
    span = max((days[-1] - days[0]).days / 365.25, 1 / 12)
    return {
        "value": round(p.cash),
        "total_pct": round((p.cash / amount - 1) * 100, 1),
        "yearly_pct": yearly(p.cash / amount, span),
        "tax": sum(y["tax"] for y in years),
        "sold_short_pct": round(p.sold_short / p.sold * 100) if p.sold else None,
        "years": [y for y in years if y["short"] or y["long"] or y["tax"]],
    }


def yearly(growth: float, years: float) -> float:
    return round((max(growth, 0.0) ** (1 / years) - 1) * 100, 1)


def comparison(
    days: Sequence[date],
    close: pd.DataFrame,
    targets: Sequence[Sequence[str]],
    average: Sequence[float],
    *,
    amount: float,
    cost: float,
    rules: TaxRules = RULES,
) -> dict[str, Any]:
    """The strategy before and after tax, beside the average stock held all the time. `average` has the
    return of the average stock for each month, in percent."""
    before = follow_money(days, close, targets, amount=amount, cost=cost, rules=NO_TAX)
    after = follow_money(days, close, targets, amount=amount, cost=cost, rules=rules)
    held = amount * (1 - cost)
    for r in average:
        held *= 1 + r / 100
    held *= 1 - cost
    span = max((days[-1] - days[0]).days / 365.25, 1 / 12)
    owed = Books(rules).settle(0, gains_of([Lot(days[0], 1.0, amount)], held, days[-1], rules))
    return {
        "amount": round(amount),
        "rules": in_words(rules),
        "before": {k: before[k] for k in ("value", "yearly_pct")},
        "after": {k: after[k] for k in ("value", "yearly_pct")},
        "tax": after["tax"],
        "sold_short_pct": after["sold_short_pct"],
        "years": after["years"],
        "held": {
            "before": {"value": round(held), "yearly_pct": yearly(held / amount, span)},
            "after": {"value": round(held - owed), "yearly_pct": yearly((held - owed) / amount, span)},
        },
    }
