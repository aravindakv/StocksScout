# 07 Your own criteria and backtests

## Combine several strategies

On the page, press **+ Add strategy**, up to eight in total. Then choose how many a stock must match: at least one, a number in between, or all. The table is sorted by **fit**, from 0 to 100, and shows which strategies each stock matched.

Every strategy can give the same number of points. A stock gets half of them for matching, and up to the other half for its place in that strategy's own order. "Counts" under **Idea, settings and weight** makes a strategy worth more than the others.

Through the API:

```json
{
  "strategy_id": "momentum_12_1",
  "weight": 2,
  "more": [
    {"strategy_id": "low_volatility_trend"},
    {"strategy_id": "rsi_pullback", "params": {"max_rsi": 45}}
  ],
  "need": 2
}
```

If two strategies exclude each other, the page says so instead of only showing an empty list. Which pairs do is shown in [strategies-and-kite-api.html](strategies-and-kite-api.html). Backtest a combination like any strategy, and remember that the more combinations you try, the more likely it is that one looks good by luck. The code is `scout/screener/engine.py`, listed in guide 06.

## 1. Add criteria to any strategy

In the web page, choose **Add a criterion**. All criteria there must hold. Through the API you can also nest them:

```json
{
  "strategy_id": "below_200dma_and_ath",
  "extra_rules": [
    {"field": "rsi14", "op": "<", "value": 50},
    {"any": [
      {"field": "vol_ratio_20d", "op": ">", "value": 1.2},
      {"field": "close", "op": ">", "other": "sma50"}
    ]}
  ]
}
```

This keeps the matches of strategy 1 whose RSI is below 50, and which have either 1.2 times the usual volume or a close above the 50-day average.

| Form | Example |
|---|---|
| Compare with a number | `{"field": "rsi14", "op": "<", "value": 40}` |
| Range | `{"field": "pct_from_ath", "op": "between", "low": -40, "high": -20}` |
| Compare with another field | `{"field": "close", "op": ">", "other": "sma50"}` |
| Scaled | `{"field": "close", "op": ">", "other": "sma200", "multiplier": 1.05}` |
| All of | `{"all": [ … ]}` |
| At least one of | `{"any": [ … ]}` |

Operators are `<`, `<=`, `>`, `>=` and `between`. Percent fields are in percent, and distances below a high are negative: 20% below is `-20`. A stock with a missing value never matches.

The list of fields is in guide 04, and in the web page when you point at a field name.

## Sector and size

Under **Sector and size**, tick what you want to see. Nothing ticked means all.

| Setting | What it does |
|---|---|
| Large, mid, small | AMFI's list, which the Indian funds must follow: the first 100 companies by value, the next 150, all others |
| Sectors | The column `Industry` of `data/universe.csv` |
| Most stocks from one sector | Keeps the best few of each sector. This is the simplest way to a list that does not depend on one industry |

The strategy still compares all stocks; the choice then removes some of its matches. Every result shows how its stocks are spread. The settings are not part of a saved strategy.

The backtest works with sectors and with the limit for one sector. **It refuses the size:** today's large companies are those that did well, so a test on them would look into the future. How to get both lists is in guides 05 and 17.

## 2. Save it as a strategy

**Save as strategy** stores the chosen strategies with their settings and weights, how many must match, and your criteria under a name, in the database. To keep plain criteria in Git instead, write them as a YAML file (guide 06). They then appear in the list, and the agents and backtests can use them like any other.

## Criteria on live prices and accounts

Fields that begin with `live_` and `acc_` work like all others, for example `live_change_pct > 2` or `acc_roce_pct > 15`. They are empty until you start the live program or import accounts (guide 17). The backtest refuses them: only today's value is known, and applying it to earlier years would be looking into the future.

## 3. How rules are evaluated

The code is `scout/common/rules.py`, listed in guide 03. Rules are data. Nothing in them is ever executed as code, so a rule from the web page or from the language model cannot do more than compare numbers.

## 4. Backtests

**`scout/screener/backtest.py`**

```python
"""Did the picks do better than the universe they were picked from?

Once a month the screen runs on what was known that day: the last stored week end of the month.
Its top picks are held with equal weight for one month and compared with the equal-weight average
of all eligible stocks.
"""

import math
from datetime import date
from typing import Any

import pandas as pd

from scout.common.contracts import BacktestRequest
from scout.screener.engine import Recipe, select, spread_out
from scout.screener.taxed import comparison

CAVEATS = [
    "Survivorship bias: the test uses today's universe, so stocks that failed or left the index are missing. "
    "Real results would usually have been worse.",
    "It assumes trades at the closing price that produced the signal. The monthly figures are before tax; "
    "the part “After tax” shows what the tax takes.",
    "Trying many parameters and keeping the best one overstates what to expect. Hold back a period to check.",
]


def backtest(r: Recipe, frames: list[tuple[date, pd.DataFrame]], req: BacktestRequest) -> dict[str, Any]:
    periods: list[dict[str, Any]] = []
    previous: set[str] = set()
    targets: list[list[str]] = []
    average: list[float] = []
    for (day, now), (_, later) in zip(frames, frames[1:], strict=False):
        sel = select(r, now, min_turnover_cr=req.min_turnover_cr)
        held = [x for x in spread_out(sel.matched, r.per_sector).index[: req.limit] if x in later.index]
        eligible = sel.universe.index.intersection(later.index)
        targets.append(held)
        if eligible.empty:
            average.append(0.0)
            continue
        returns = (later.loc[eligible, "close"] / now.loc[eligible, "close"] - 1) * 100
        benchmark = float(returns.mean())
        average.append(benchmark)
        if not held:
            previous = set()
            periods.append(
                {"date": day, "picks": 0, "picks_return": None, "universe_return": round(benchmark, 2)}
            )
            continue
        # Share of the portfolio that was replaced; each replacement is one sale and one purchase.
        turnover = len(set(held) - previous) / len(held)
        cost = turnover * 2 * req.cost_pct_per_trade_side
        previous = set(held)
        periods.append(
            {
                "date": day,
                "picks": len(held),
                "universe_return": round(benchmark, 2),
                "picks_return": round(float(returns.loc[held].mean()) - cost, 2),
            }  # fmt: skip
        )
    excess = pd.Series([p["picks_return"] - p["universe_return"] for p in periods if p["picks"]], dtype=float)
    n = len(excess)
    spread = float(excess.std(ddof=1)) if n > 1 else 0.0
    t = round(float(excess.mean()) / (spread / math.sqrt(n)), 2) if spread > 0 else None
    return {
        "strategy_id": r.key,
        "strategy_name": r.label,
        "strategy_version": r.version,
        "months": len(periods),
        "months_with_picks": n,
        "average_monthly_excess_pct": round(float(excess.mean()), 2) if n else None,
        "months_ahead_pct": round(float((excess > 0).mean()) * 100, 1) if n else None,
        "t_statistic": t,
        "reading": reading(n, t),
        "caveats": CAVEATS,
        "periods": periods,
        "after_tax": after_tax(frames, targets, average, req) if n else None,
    }


def after_tax(
    frames: list[tuple[date, pd.DataFrame]],
    targets: list[list[str]],
    average: list[float],
    req: BacktestRequest,
) -> dict[str, Any]:
    ever = sorted({s for t in targets for s in t})
    close = pd.DataFrame([f["close"].reindex(ever) for _, f in frames], index=range(len(frames)))
    return comparison(
        [d for d, _ in frames],
        close,
        targets,
        average,
        amount=req.amount,
        cost=req.cost_pct_per_trade_side / 100,
    )


def reading(n: int, t: float | None) -> str:
    if n < 24 or t is None:
        return "Too few months with picks to conclude anything."
    if t >= 3:
        return "The picks beat the universe by more than luck easily explains. The caveats still apply."
    if t <= -3:
        return "The picks did worse than the universe by more than luck easily explains."
    return "The difference is small enough to be luck. Treat the strategy as unproven."
```


How to read the first part of the result:

| Value | Meaning |
|---|---|
| Average monthly excess | How much more the picks returned than the average stock, per month, after costs |
| Months ahead | Share of months in which the picks did better |
| t | Size of the difference compared with its own ups and downs. Beyond 3 or -3, luck is an unlikely explanation |

Many people use 2 as the limit for t. With 13 strategies and many settings to try, a value of 2 turns up by chance quite often, so this project asks for 3.

### After tax

**`scout/common/tax.py`**

```python
"""Indian capital gains tax on listed shares sold on the exchange.

  held up to 12 months      20% of the gain
  held for longer           12.5% of the gain above ₹1.25 lakh in a financial year (April to March)

Losses count first. A short-term loss reduces short-term gains, then long-term ones. A long-term loss
reduces long-term gains only. What is left over can be used for eight more years.

An estimate for your own planning, not tax advice. It leaves out the 4% health and education cess, any
surcharge, and everything else in your tax return. If the law changes, change the numbers in TaxRules.
"""

import calendar
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date


@dataclass(frozen=True)
class TaxRules:
    short_pct: float = 20.0
    long_pct: float = 12.5
    long_free: float = 125_000.0  # of long-term gains in each financial year
    long_after_months: int = 12
    cess_pct: float = 0.0  # 4.0 adds the health and education cess: 20% becomes 20.8%
    keep_losses_years: int = 8


RULES = TaxRules()


def add_months(day: date, months: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def is_long(bought: date, sold: date, rules: TaxRules = RULES) -> bool:
    """Long-term means more than twelve months, so the anniversary itself is still short-term."""
    return sold > add_months(bought, rules.long_after_months)


def tax_year(day: date) -> int:
    """The calendar year in which the financial year begins."""
    return day.year if day.month >= 4 else day.year - 1


def year_name(year: int) -> str:
    return f"{year}-{(year + 1) % 100:02d}"


@dataclass(frozen=True)
class Lot:
    """Shares that were bought together."""

    bought: date
    quantity: float
    price: float


@dataclass
class Gains:
    """Net gains of one financial year. Negative means a loss."""

    short: float = 0.0
    long: float = 0.0

    def add(self, gain: float, *, long: bool) -> None:
        if long:
            self.long += gain
        else:
            self.short += gain

    def plus(self, other: "Gains") -> "Gains":
        return Gains(self.short + other.short, self.long + other.long)


def take(lots: deque[Lot], quantity: float) -> list[Lot]:
    """Removes shares from the oldest lots first, as the law wants it for a demat account."""
    out: list[Lot] = []
    while quantity > 1e-9 and lots:
        lot = lots[0]
        n = min(lot.quantity, quantity)
        out.append(replace(lot, quantity=n))
        quantity -= n
        if lot.quantity - n > 1e-9:
            lots[0] = replace(lot, quantity=lot.quantity - n)
        else:
            lots.popleft()
    return out


def gains_of(sold: Iterable[Lot], price: float, day: date, rules: TaxRules = RULES) -> Gains:
    g = Gains()
    for lot in sold:
        g.add((price - lot.price) * lot.quantity, long=is_long(lot.bought, day, rules))
    return g


@dataclass
class Books:
    """Settles one financial year after the other, and remembers unused losses."""

    rules: TaxRules = RULES
    losses: list[tuple[int, bool, float]] = field(default_factory=list)  # year, long-term, amount

    def settle(self, year: int, g: Gains) -> float:
        short, long = g.short, g.long
        if short < 0 < long:
            used = min(-short, long)
            short, long = short + used, long - used
        left = []
        for made, was_long, amount in self.losses:  # oldest first
            if year - made > self.rules.keep_losses_years:
                continue
            if not was_long and short > 0:
                used = min(amount, short)
                short, amount = short - used, amount - used
            if long > 0:
                used = min(amount, long)
                long, amount = long - used, amount - used
            if amount > 1e-9:
                left.append((made, was_long, amount))
        left += [(year, was_long, -v) for was_long, v in ((False, short), (True, long)) if v < 0]
        self.losses = left
        r = self.rules
        tax = max(short, 0) * r.short_pct / 100 + max(long - r.long_free, 0) * r.long_pct / 100
        return tax * (1 + r.cess_pct / 100)


def tax_on(g: Gains, before: Gains | None = None, rules: TaxRules = RULES) -> float:
    """What a sale adds to the tax of a year in which the gains `before` were made already. Negative if
    its losses save tax."""
    start = before or Gains()
    return Books(rules).settle(0, start.plus(g)) - Books(rules).settle(0, start)


def in_words(rules: TaxRules = RULES) -> str:
    """The rules in one sentence, for the page. It always matches the numbers above."""
    extra = f" plus {rules.cess_pct:g}% cess" if rules.cess_pct else ", without cess and surcharge"
    return (
        f"{rules.short_pct:g}% on gains from shares held up to {rules.long_after_months} months, "
        f"{rules.long_pct:g}% on longer ones above ₹{rules.long_free / 100_000:g} lakh in a financial year{extra}"
    )
```


**`scout/screener/taxed.py`**

```python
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
```


A strategy that changes its stocks every month sells almost everything within a year, so it pays 20% of its gains. Someone who holds pays 12.5%, once, and nothing on the first ₹1.25 lakh of each financial year. The part **After tax** shows what that difference costs.

| Point | How it is done |
|---|---|
| Money | ₹5 lakh are really followed, with every purchase and its date. Change the amount and press **Calculate again**: with small amounts, the free ₹1.25 lakh weigh more |
| Which shares are sold | The oldest first, as the law wants it |
| When tax is paid | In April, out of the same money. What is gone no longer earns anything |
| Losses | Reduce later gains for eight years. A long-term loss reduces long-term gains only |
| The end | Everything is sold on the last day, also in the comparison |
| Rates | Today's, for all years. The question is what the strategy leaves from now on |
| Comparison | The average stock, bought once and held, like an index fund |
| Left out | The 4% cess, a surcharge, and dividends. With `cess_pct=4` in `tax.py`, 20% becomes 20.8% |

The rates still apply in the financial year 2026-27 ([Business Standard](https://www.business-standard.com/budget/news/budget-2026-ltcg-tax-rates-unchanged-for-fy27-fm-sitharaman-126020100424_1.html)). If a budget changes them, change `TaxRules` in `tax.py`; nothing else.

### What to watch out for

The largest flaw is **survivorship bias**. The test uses the stocks that are in your list today. Companies that collapsed are missing, so the past looks better than it was. Strategies that buy fallen stocks, such as 1 and 11, are affected most.

To avoid fooling yourself:

1. Write down the setting and your reason before you run the test.
2. Run it once.
3. If you change something, say so in your notes, and count how often you tried.
4. Follow the strategy on paper for some months before you believe it.

## 5. Test one stock, or the stocks you tick

The backtest above asks: *does this strategy pick better stocks than the average?* This one asks: *when this strategy matched this stock, was that a better moment than others?*

| Where | What it tests |
|---|---|
| Under **One stock**: enter a symbol, press **Test these settings on it** | The settings in the form, on one stock. It need not match today |
| Below a result: tick stocks, press **Test ticked stocks on the past** | The settings of that result, on up to 20 stocks |
| The same button below **Suggestions** | The price rules behind the suggestions |
| **Holdings**: **Test my holdings on the past** | The same rules, on what you hold |

**How it works.** At the end of each past month, the strategy runs on all your stocks, as it would have then. For each month end on which your stock matched, the test looks at the price 1, 3 and 6 months later. It compares that with what the same stock usually did in 1, 3 and 6 months. So a stock that simply rose for years earns no praise for that.

| On the page | Meaning |
|---|---|
| Separate occasions | Matches in neighbouring months share most of their future, so they count as one. Below 10, the test refuses a verdict |
| Return after a match, usual return | The difference between these two is the result |
| Average of all stocks, same months | If this is just as high, the whole market rose, not your stock |
| Luck check | The same pattern of purchases is moved to all other months. This is the share of positions with a difference at least as large. Above 5%: treat it as luck |
| Return by the rule, return if held | ₹100 that is in the stock only while it matches, and ₹100 that always stays in it |
| The same after tax | ₹5 lakh in this stock alone, with capital gains tax, sold on the last day |
| Worst fall | The largest loss from a high point, at month ends. Some rules earn less than holding but spare you the worst fall |

The verdict looks at 3 months only. That was decided before any test ran. Choosing the best of three columns afterwards would find "success" in noise.

**How much it can tell you.** This was measured with invented prices in which the truth was known:

| Truth in the invented prices | Found with one stock | Found with five stocks |
|---|---|---|
| No advantage at all | 1 to 4 of 100 tests wrongly gave a hint | 3 to 5 of 100, with three stocks |
| Matches add 2% a month | 5 of 100 | 27 of 100 |
| Matches add 4% a month | 16 of 100 | 52 of 100 |
| Matches add 8% a month | 31 of 100 | 57 of 100 |

So it seldom cheers for nothing, but with one stock it also misses most real advantages. "Too few" or "could be luck" does not mean that a strategy is useless. **Tick several stocks if you can.** Real stocks rise and fall together more than the invented ones, so five of them will tell you somewhat less than this table says.

Use it to:

- drop a combination that did badly on the stocks you care about,
- see how often a signal comes at all, and how long you would have waited,
- see the worst fall before you live through one,
- look at the dates of old matches in a chart in Kite.

Do not use it to look for the strategy that fits one stock best. With 13 strategies and many settings, one will always look good.

**`scout/screener/stock_test.py`**

```python
"""How did a strategy work on the stocks that you chose?

The other backtest asks whether a strategy picks better stocks than the average. This one asks about
timing: after the month ends on which this stock matched, did it do better than it usually does? So
the stock is compared with itself, and a stock that simply rose for years earns no praise for that.

One stock gives few occasions, and few occasions prove little. The test therefore counts how many
separate ones there were, and how often the same pattern of purchases, moved to other months, would
have done as well. If that happens often, the result is luck until proven otherwise.
"""

from collections.abc import Sequence
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from scout.common.contracts import StockTestRequest
from scout.common.rules import RuleError
from scout.common.tax import in_words
from scout.screener.engine import Recipe, select
from scout.screener.taxed import follow_money

HORIZONS = (1, 3, 6)  # months after the signal
MAIN = 3  # the verdict looks at this one only: choosing the best of three afterwards would be cheating
ENOUGH = 10  # separate occasions
LUCK_PCT = 5.0
CAVEATS = [
    "Only month ends are looked at. A signal that came and went within a month is not seen.",
    "You choose the stock today, knowing that it survived. Companies that failed are not in your list.",
    "It assumes trades at the closing price that produced the signal. Dividends are left out, and only "
    "the columns “after tax” include tax.",
    "The more strategies and stocks you try, the more likely it is that one looks good by luck. About one "
    "test in twenty does.",
]


def separate(months: Sequence[int], gap: int) -> int:
    """Matches in neighbouring months share most of their future, so they are one occasion, not several."""
    count, free_from = 0, -1
    for m in sorted(set(months)):
        if m >= free_from:
            count, free_from = count + 1, m + gap
    return count


def luck(series: list[tuple[np.ndarray, np.ndarray]]) -> float | None:
    """`series` has one pair for each stock: what followed each month, and whether it matched there.
    Moves the pattern of matches through time, for all stocks together, and returns in how many percent
    of all positions the difference was at least as large, up or down. The pattern stays whole, so
    matches that come in clusters stay in clusters."""
    longest = max((len(after) for after, _ in series), default=0)

    def edge(shift: int) -> float:
        gains = [(after - after.mean())[np.roll(hit, shift)] for after, hit in series]
        return float(np.concatenate(gains).mean())

    if longest < 2 or not any(hit.any() for _, hit in series):
        return None
    edges = np.array([edge(s) for s in range(longest)])
    if np.allclose(edges, edges[0]):
        return None  # it matched always, so there is nothing to compare
    return round(float((np.abs(edges) >= abs(edges[0]) - 1e-9).mean()) * 100, 1)


def worst_fall(values: list[float]) -> float:
    v = np.array(values)
    return round(float((v / np.maximum.accumulate(v) - 1).min()) * 100, 1)


def follow(close: np.ndarray, hit: np.ndarray, cost: float) -> dict[str, Any]:
    """₹1 that is in the stock only while it matches, and ₹1 that stays in it. Decided once a month."""
    rule, hold, inside = [1.0], [1.0 - cost], False
    for i in range(len(close) - 1):
        change = close[i + 1] / close[i]
        value = rule[-1]
        if bool(hit[i]) != inside:
            value, inside = value * (1 - cost), bool(hit[i])
        rule.append(value * (change if inside else 1))
        hold.append(hold[-1] * change)
    if inside:
        rule[-1] *= 1 - cost
    hold[-1] *= 1 - cost
    return {
        "months_invested": int(hit[:-1].sum()),
        "rule_total_pct": round((rule[-1] - 1) * 100, 1),
        "hold_total_pct": round((hold[-1] - 1) * 100, 1),
        "rule_worst_fall_pct": worst_fall(rule),
        "hold_worst_fall_pct": worst_fall(hold),
    }


def after_tax(
    days: Sequence[date], close: np.ndarray, hit: np.ndarray, amount: float, cost: float
) -> dict[str, Any]:
    """The same two ways, with capital gains tax. Each stock is taxed as if it were the only one."""
    frame = pd.DataFrame({"x": close})
    both = {
        "rule": follow_money(days, frame, [["x"] if h else [] for h in hit], amount=amount, cost=cost),
        "hold": follow_money(days, frame, [["x"]] * len(days), amount=amount, cost=cost),
    }
    return {f"{k}_after_tax_pct": v["total_pct"] for k, v in both.items()} | {
        f"{k}_tax": v["tax"] for k, v in both.items()
    }


def stock_test(r: Recipe, frames: list[tuple[date, pd.DataFrame]], req: StockTestRequest) -> dict[str, Any]:
    wanted, days = list(dict.fromkeys(req.symbols)), [d for d, _ in frames]
    selections = [select(r, f, min_turnover_cr=req.min_turnover_cr) for _, f in frames]
    # One column per stock, one row per month end.
    close = pd.DataFrame([f["close"].reindex(wanted) for _, f in frames], index=range(len(frames)))
    eligible = pd.DataFrame([[s in x.universe.index for s in wanted] for x in selections], columns=wanted)
    hit = pd.DataFrame([[s in x.matched.index for s in wanted] for x in selections], columns=wanted)
    names = {s: str(f.at[s, "name"]) for _, f in frames for s in wanted if s in f.index}

    skipped = [
        {
            "symbol": s,
            "reason": "less than a year of prices, or too little traded all the time"
            if s in names
            else "not in your stock list",
        }
        for s in wanted
        if eligible[s].sum() < MAIN + 2
    ]
    tested = [s for s in wanted if s not in {x["symbol"] for x in skipped}]
    if not tested:
        raise RuleError("; ".join(f"{x['symbol']}: {x['reason']}" for x in skipped))

    trade = 2 * req.cost_pct_per_trade_side  # one purchase and one sale
    after = {h: (close.shift(-h) / close - 1) * 100 - trade for h in HORIZONS}
    market = {h: average_stock(selections, frames, h) - trade for h in HORIZONS}
    horizons = []
    for h in HORIZONS:
        series, months, others = [], [], []
        for s in tested:
            known = eligible[s] & after[h][s].notna()
            series.append((after[h].loc[known, s].to_numpy(), hit.loc[known, s].to_numpy()))
            mine = [m for m in after[h].index[known] if hit.at[m, s]]
            months += mine
            others += [market[h][m] for m in mine]
        gains = np.concatenate([a[x] for a, x in series])
        n = len(gains)
        # What the same stocks did on average: each stock counts as often as it matched.
        usual = np.concatenate([np.full(int(x.sum()), a.mean()) for a, x in series if len(a)])
        horizons.append(
            {
                "months": h,
                "matches": n,
                "separate": separate(months, h),
                "average_pct": round(float(gains.mean()), 2) if n else None,
                "usual_pct": round(float(usual.mean()), 2) if n else None,
                "market_pct": round(float(np.mean(others)), 2) if n else None,
                "gained_pct": round(float((gains > 0).mean()) * 100) if n else None,
                "luck_pct": luck(series),
            }
        )

    stocks, occasions = [], []
    for s in tested:
        there = close[s].notna()
        first = int(eligible[s].idxmax())  # before that, the strategy could not judge it
        span = there & (there.index >= first)
        known = eligible[s] & after[MAIN][s].notna()
        chosen = known & hit[s]
        stocks.append(
            {
                "symbol": s,
                "name": names[s],
                "months_tested": int(eligible[s].sum()),
                "matches": int((hit[s] & eligible[s]).sum()),
                "average_pct": mean(after[MAIN].loc[chosen, s]),
                "usual_pct": mean(after[MAIN].loc[known, s]),
                **follow(
                    close.loc[span, s].to_numpy(),
                    hit.loc[span, s].to_numpy(),
                    req.cost_pct_per_trade_side / 100,
                ),
                **after_tax(
                    [d for d, there in zip(days, span, strict=True) if there],
                    close.loc[span, s].to_numpy(),
                    hit.loc[span, s].to_numpy(),
                    req.amount,
                    req.cost_pct_per_trade_side / 100,
                ),
            }
        )
        occasions += [
            {
                "symbol": s,
                "date": days[m],
                "price": round(float(close.at[m, s]), 2),
                "after": {str(h): number(after[h].at[m, s]) for h in HORIZONS},
            }
            for m in hit.index[hit[s]]
        ]
    main = next(x for x in horizons if x["months"] == MAIN)
    return {
        "strategy_id": r.key,
        "strategy_name": r.label,
        "strategy_version": r.version,
        "first": days[0],
        "last": days[-1],
        "main_months": MAIN,
        "reading": reading(main),
        "horizons": horizons,
        "stocks": stocks,
        "occasions": sorted(occasions, key=lambda o: (o["date"], o["symbol"]), reverse=True),
        "prices": [
            {"date": days[m], "close": round(float(p), 2), "matched": bool(hit.at[m, tested[0]])}
            for m, p in close[tested[0]].dropna().items()
        ]
        if len(tested) == 1
        else [],
        "not_tested": skipped,
        "cost_pct": trade,
        "amount": req.amount,
        "tax_rules": in_words(),
        "caveats": CAVEATS,
    }


def average_stock(selections: list[Any], frames: list[tuple[date, pd.DataFrame]], h: int) -> pd.Series:
    """What the average eligible stock did in the `h` months after each month end, in percent."""
    out = {}
    for m in range(len(frames)):
        if m + h < len(frames):
            now, later = selections[m].universe["close"], frames[m + h][1]["close"]
            both = now.index.intersection(later.index)
            out[m] = float((later[both] / now[both] - 1).mean() * 100) if len(both) else np.nan
        else:
            out[m] = np.nan
    return pd.Series(out)


def number(v: float) -> float | None:
    return None if pd.isna(v) else round(float(v), 2)


def mean(v: pd.Series) -> float | None:
    return number(v.mean()) if len(v) else None


def reading(m: dict[str, Any]) -> str:
    if not m["matches"]:
        return "It never matched at a month end that is long enough ago, so there is nothing to judge."
    if m["luck_pct"] is None:
        return "It matched every time, so there are no other months to compare with."
    if m["separate"] < ENOUGH:
        times = "one occasion" if m["separate"] == 1 else f"{m['separate']} separate occasions"
        return f"Only {times}. That is too few to conclude anything, however good or bad the averages look."
    if m["luck_pct"] > LUCK_PCT:
        return "The difference from other months is small enough to be luck. Treat the strategy as unproven here."
    better = m["average_pct"] > m["usual_pct"]
    return (
        f"After these signals it did {'better' if better else 'worse'} than usual, and luck explains that less "
        "easily. This is a hint, not a proof: about one test in twenty looks like this by luck alone."
    )
```


## 6. The screener API

**`scout/screener/app.py`**

```python
"""Screener service: strategies, custom criteria, backtests. It keeps no market data of its own."""

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import pathlib
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Any

import pandas as pd
import structlog
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from prometheus_client import Gauge

from scout.common import rules
from scout.common.config import CommonSettings
from scout.common.contracts import (
    AdviceRequest,
    BacktestRequest,
    ChosenStocks,
    CustomStrategy,
    ScreenRequest,
    ScreenResult,
    Selectable,
    StockTestRequest,
)
from scout.common.db import make_pool, ping
from scout.common.extra_fields import TODAY_FIELDS
from scout.common.plugins import PluginHost, watch
from scout.common.resilience import CircuitOpenError, ResilientClient, UpstreamError
from scout.common.service import create_app, require_internal
from scout.screener import advice, today
from scout.screener.backtest import backtest
from scout.screener.engine import MIN_HISTORY, UNKNOWN, Part, Recipe, fields_used, frame_from, run
from scout.screener.engine import settings as strategy_settings
from scout.screener.stock_test import stock_test
from scout_sdk import Strategy

log = structlog.get_logger()
settings = CommonSettings()  # type: ignore[call-arg]
pool = make_pool(settings.database_url, max_size=4)
plugins = PluginHost(settings.plugins_dir)
PRICES_AS_OF = Gauge("market_data_as_of_seconds", "Date of the newest prices, as a Unix time")
market = ResilientClient("marketdata", settings.marketdata_url, settings.internal_token, timeout=20)
CACHE_SECONDS = 60
TODAY_SECONDS = 10  # live prices and accounts
HISTORY_SECONDS = 600
KEEP_RUNS_DAYS = 365


class Snapshot:
    """The latest features, cached for a minute. If market data is down, the last copy is still
    served and marked stale: yesterday's prices are more useful than an error, if they say so."""

    def __init__(self) -> None:
        self.frame: pd.DataFrame | None = None
        self.as_of: date | None = None
        self.loaded = 0.0
        self.today: dict[str, Any] = {"quotes": [], "accounts": []}
        self.today_loaded = float("-inf")
        self.lock = asyncio.Lock()

    async def get(self) -> tuple[pd.DataFrame, date, bool]:
        async with self.lock:  # one refresh at a time, however many requests are waiting
            stale = False
            if self.frame is None or time.monotonic() - self.loaded > CACHE_SECONDS:
                try:
                    body = await market.request("GET", "/v1/features")
                except (UpstreamError, CircuitOpenError):
                    if self.frame is None:
                        raise
                    stale = True
                    log.warning("serving_stale_features", as_of=str(self.as_of))
                else:
                    if body["as_of"] is None:
                        raise HTTPException(
                            409,
                            "no market data yet. The loader brings it (scripts/loader.sh status), or run scripts/sync.sh",
                        )
                    self.frame, self.as_of = (
                        frame_from(body["rows"], plugins.current.fields),
                        date.fromisoformat(body["as_of"]),
                    )
                    PRICES_AS_OF.set(datetime.combine(self.as_of, datetime.min.time(), UTC).timestamp())
                    self.loaded = time.monotonic()
            if time.monotonic() - self.today_loaded > TODAY_SECONDS:
                try:
                    self.today = await market.request("GET", "/v1/today")
                except (UpstreamError, CircuitOpenError):
                    # An old price must not look like a live one. Accounts change slowly and may stay.
                    self.today = {"quotes": [], "accounts": self.today["accounts"]}
                self.today_loaded = time.monotonic()
            assert self.frame is not None and self.as_of is not None
            return today.join(self.frame, self.today), self.as_of, stale

    def expire(self) -> None:
        self.loaded = float("-inf")


snapshot = Snapshot()


async def forget_old_runs() -> None:
    """Once a day. Every replica does it; deleting twice does no harm."""
    while True:
        with contextlib.suppress(Exception):
            async with pool.connection() as conn:
                await conn.execute(
                    "delete from runs where created_at < now() - make_interval(days => %s)", (KEEP_RUNS_DAYS,)
                )
        await asyncio.sleep(86_400)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await pool.open()
    await asyncio.to_thread(plugins.refresh)  # before the service reports that it is ready
    tasks = [
        asyncio.create_task(watch(plugins, settings.plugins_check_seconds, after=snapshot.expire)),
        asyncio.create_task(forget_old_runs()),
    ]
    yield
    for task in tasks:
        task.cancel()
    await market.aclose()
    await pool.close()


app = create_app("screener", lifespan=lifespan, ready=lambda: ping(pool), log_level=settings.log_level)
api = APIRouter(prefix="/v1", dependencies=[Depends(require_internal(settings.internal_token))])


@app.exception_handler(rules.RuleError)
async def bad_rule(_: Request, exc: rules.RuleError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=422)


def version_of(definition: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()[:12]


async def saved_definitions(ids: list[str]) -> dict[str, dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute("select id, definition from custom_strategies where id = any(%s)", (ids,))
        return {r["id"]: r["definition"] for r in await cur.fetchall()}


async def resolve(req: Selectable) -> Recipe:
    """Turns IDs into strategies. A saved combination stands for the strategies it consists of."""
    catalogue = plugins.current.strategies  # one picture for the whole request
    asked = [req, *req.more]
    stored = await saved_definitions([p.strategy_id for p in asked if p.strategy_id not in catalogue])
    parts: list[Part] = []
    extra, need, saved_id, name = list(req.extra_rules), req.need, "", ""
    for i, p in enumerate(asked):
        if s := catalogue.get(p.strategy_id):
            parts.append(Part(s, p.params, p.weight))
            continue
        if p.strategy_id not in stored:
            raise HTTPException(404, f"no strategy with id {p.strategy_id}")
        c = CustomStrategy(**stored[p.strategy_id])
        if not c.parts:
            parts.append(
                Part(
                    rules.as_strategy(p.strategy_id, c, version_of(stored[p.strategy_id])), p.params, p.weight
                )
            )
            continue
        if i or p.params:
            raise rules.RuleError(f"“{c.name}” is a combination. Use it alone or first, without settings.")
        for q in c.parts:
            if q.strategy_id not in catalogue:
                raise HTTPException(404, f"“{c.name}” uses {q.strategy_id}, which no longer exists")
            parts.append(Part(catalogue[q.strategy_id], q.params, q.weight))
        extra, need = [*c.rules, *extra], need or c.need
        if not req.more:
            saved_id, name = p.strategy_id, c.name
    return Recipe(
        tuple(parts),
        tuple(extra),
        need or 1,
        tuple(req.sectors),
        tuple(req.sizes),
        req.per_sector,
        saved_id,
        name,
    )


@api.get("/strategies")
async def list_strategies() -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute("select id, definition from custom_strategies order by name")
        stored = [(r["id"], CustomStrategy(**r["definition"])) for r in await cur.fetchall()]
    catalogue = plugins.current.strategies
    listed: list[tuple[Strategy, bool, list[str]]] = [(s, False, []) for s in catalogue.values()]
    for id, c in stored:
        names = [
            catalogue[p.strategy_id].name if p.strategy_id in catalogue else p.strategy_id for p in c.parts
        ]
        listed.append((rules.as_strategy(id, c, ""), True, names))
    return [
        {
            "id": s.id, "name": s.name, "custom": custom, "parts": names, "version": s.version,
            "idea": s.idea or (f"Combines {', '.join(names)}." if names else ""),
            "risk": s.risk, "keywords": s.keywords, "rank_by": s.rank_by, "descending": s.descending,
            "params": s.params.model_json_schema().get("properties", {}),
        }
        for s, custom, names in listed
    ]  # fmt: skip


@api.get("/fields")
async def fields() -> dict[str, str]:
    return plugins.current.fields | TODAY_FIELDS


@api.get("/classes")
async def classes() -> dict[str, dict[str, int]]:
    """The sectors and sizes that your stocks have, with the number of stocks in each."""
    frame, _, _ = await snapshot.get()
    counts = {c: frame[c].replace("", UNKNOWN).value_counts().sort_index() for c in ("sector", "size")}
    return {c: {str(k): int(v) for k, v in n.items()} if frame[c].any() else {} for c, n in counts.items()}


@api.get("/plugins")
async def plugin_status() -> list[dict[str, Any]]:
    return [dataclasses.asdict(s) for s in plugins.current.status]


@api.post("/screens")
async def screen(req: ScreenRequest) -> ScreenResult:
    recipe = await resolve(req)
    frame, as_of, stale = await snapshot.get()
    result = await asyncio.to_thread(run, recipe, frame, req, as_of=as_of, stale=stale)
    async with pool.connection() as conn:
        await conn.execute(
            """insert into runs (id, strategy_id, strategy_version, request, as_of, matched, symbols)
               values (%s, %s, %s, %s, %s, %s, %s)""",
            (
                result.run_id,
                recipe.key,
                recipe.version,
                req.model_dump_json(),
                as_of,
                result.matched,
                [r.symbol for r in result.rows],
            ),
        )
    return result


@api.post("/custom-strategies", status_code=201)
async def save_custom(c: CustomStrategy) -> dict[str, str]:
    known = plugins.current.fields | TODAY_FIELDS
    rules.check(c.rules, known)
    if c.rank_by not in known:
        raise rules.RuleError(f"unknown field: {c.rank_by}")
    for p in c.parts:
        if (s := plugins.current.strategies.get(p.strategy_id)) is None:
            raise rules.RuleError(
                f"{p.strategy_id} cannot be part of a combination: it is not a strategy file"
            )
        strategy_settings(s, p.params)  # refuses wrong settings now, not at the first use
    slug = re.sub(r"[^a-z0-9]+", "_", c.name.lower()).strip("_") or uuid.uuid4().hex[:8]
    async with pool.connection() as conn:
        cur = await conn.execute(
            """insert into custom_strategies (id, name, definition) values (%s, %s, %s)
               on conflict (id) do nothing returning id""",
            (f"custom_{slug}", c.name, json.dumps(c.model_dump(exclude_none=True))),
        )
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(409, "a strategy with this name exists already")
    return {"id": row["id"]}


@api.delete("/custom-strategies/{strategy_id}")
async def delete_custom(strategy_id: str) -> dict[str, int]:
    async with pool.connection() as conn:
        cur = await conn.execute("delete from custom_strategies where id = %s", (strategy_id,))
    if cur.rowcount == 0:
        raise HTTPException(404, "no such custom strategy")
    return {"deleted": cur.rowcount}


async def testable(req: Selectable) -> Recipe:
    if req.sizes:
        raise rules.RuleError(
            "the size of a company is known for today only. Today's large companies are those that did well, so a "
            "test on them would be looking into the future. Clear the choice of size for the backtest"
        )
    recipe = await resolve(req)
    if of_today := sorted(fields_used(recipe) & TODAY_FIELDS.keys()):
        raise rules.RuleError(
            f"{', '.join(of_today)} cannot be tested on the past: only today's value is known, and using it "
            "for earlier years would be looking into the future"
        )
    return recipe


@api.post("/backtests")
async def run_backtest(req: BacktestRequest) -> dict[str, Any]:
    recipe = await testable(req)
    return await asyncio.to_thread(backtest, recipe, await history.get(), req)


@api.post("/backtests/stocks")
async def run_stock_test(req: StockTestRequest) -> dict[str, Any]:
    recipe = await testable(req)
    return await asyncio.to_thread(stock_test, recipe, await history.get(), req)


class History:
    """What was known at the end of each month. Kept for some minutes, because people try a strategy on
    one stock after another, and loading five years takes longer than testing them."""

    def __init__(self) -> None:
        self.frames: list[tuple[date, pd.DataFrame]] = []
        self.loaded, self.fields = float("-inf"), set[str]()
        self.lock = asyncio.Lock()

    async def get(self) -> list[tuple[date, pd.DataFrame]]:
        async with self.lock:
            fields = plugins.current.fields
            if time.monotonic() - self.loaded > HISTORY_SECONDS or self.fields != set(fields):
                frames = []
                for day in await market.request("GET", "/v1/features/month-ends"):
                    body = await market.request("GET", "/v1/features", params={"as_of": day})
                    frames.append((date.fromisoformat(day), frame_from(body["rows"], fields)))
                if len(frames) < 3:  # not kept, so that a sync counts at once
                    raise HTTPException(409, "not enough history for a backtest")
                self.frames, self.loaded, self.fields = frames, time.monotonic(), set(fields)
            return self.frames


history = History()


# ---------- suggestions ----------
def policy() -> advice.Policy:
    """Read for each request, so a change in the file counts at once."""
    return advice.load(
        pathlib.Path(settings.plugins_dir) / "advice.yaml", {*plugins.current.fields, *TODAY_FIELDS}
    )


@api.post("/advice")
async def suggestions(req: AdviceRequest) -> dict[str, Any]:
    p = policy()
    frame, as_of, stale = await snapshot.get()
    holdings = await market.request("GET", "/v1/holdings")
    if req.scope == "holdings":
        wanted = [h["symbol"] for h in holdings if h["symbol"] in frame.index]
    elif req.scope == "symbols":
        wanted = [s for s in dict.fromkeys(req.symbols) if s in frame.index]
    else:
        ok = frame[
            (frame["turnover_cr_20d"] >= req.min_turnover_cr) & (frame["history_sessions"] >= MIN_HISTORY)
        ]
        points = advice.score(p.checks, advice.votes(p.checks, ok)).sort_index()
        wanted = list(points.sort_values(ascending=False, kind="stable").index[: req.limit])
    news = await market.request("GET", "/v1/news", params={"symbol": wanted[:50]}) if wanted else []
    rows = advice.suggest(p, frame.loc[wanted], holdings, news, frame["sector"].to_dict())
    return {"as_of": as_of, "stale": stale, "rows": rows, "notes": advice.remarks(rows)}


@api.post("/advice/backtest")
async def test_the_rules() -> dict[str, Any]:
    req = BacktestRequest(strategy_id="advice")
    return await asyncio.to_thread(
        backtest, Recipe((Part(advice.as_strategy(policy()), {}),)), await history.get(), req
    )


@api.post("/advice/backtest/stocks")
async def test_the_rules_on_stocks(req: ChosenStocks) -> dict[str, Any]:
    recipe = Recipe((Part(advice.as_strategy(policy()), {}),))
    test = StockTestRequest(strategy_id="advice", symbols=req.symbols)
    return await asyncio.to_thread(stock_test, recipe, await history.get(), test)


app.include_router(api)
```


If the market-data service is down, the screener continues with its last copy and marks the result as stale. The page then shows a warning.

## Checkpoint

**`tests/unit/test_rules.py`**

```python
import numpy as np
import pandas as pd
import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import TypeAdapter, ValidationError

from scout.common.contracts import Rule
from scout.common.rules import RuleError, check, evaluate

F = pd.DataFrame(
    {"close": [100, 50, np.nan], "sma200": [90, 60, 70], "rsi14": [30, 70, 50]}, index=list("ABC")
)
rule = TypeAdapter(Rule).validate_python


def hits(r) -> list[str]:
    return list(F.index[evaluate(rule(r), F)])


def test_operators():
    assert hits({"field": "close", "op": ">", "value": 60}) == ["A"]
    assert hits({"field": "close", "op": "<", "other": "sma200"}) == ["B"]
    assert hits({"field": "rsi14", "op": "between", "low": 40, "high": 60}) == ["C"]


def test_nesting():
    r = {"any": [{"field": "rsi14", "op": "<", "value": 40},
                 {"all": [{"field": "rsi14", "op": ">", "value": 60}, {"field": "close", "op": "<", "value": 60}]}]}  # fmt: skip
    assert hits(r) == ["A", "B"]


def test_missing_values_never_match():
    assert "C" not in hits({"field": "close", "op": ">", "value": 0})
    assert "C" not in hits({"field": "close", "op": "<=", "value": 1e9})


@pytest.mark.parametrize(
    "bad",
    [
        {"field": "close", "op": ">"},
        {"field": "close", "op": ">", "value": 1, "other": "sma200"},
        {"field": "close", "op": "between", "low": 5, "high": 1},
        {"field": "close", "op": "==", "value": 1},
        {"field": "__import__('os')", "op": ">", "value": 1},
        {"all": []},
    ],
)
def test_malformed_rules_are_rejected(bad):
    with pytest.raises(ValidationError):
        rule(bad)


def test_unknown_field_and_deep_nesting():
    with pytest.raises(RuleError, match="pe_ratio"):
        check([rule({"field": "pe_ratio", "op": "<", "value": 20})], F.columns)
    deep = {"field": "close", "op": ">", "value": 1}
    for _ in range(8):
        deep = {"all": [deep]}
    with pytest.raises(RuleError, match="nested"):
        check([rule(deep)], F.columns)


@given(st.floats(-1e6, 1e6), st.sampled_from(["<", "<=", ">", ">="]))
def test_agrees_with_python(value, op):
    got = evaluate(rule({"field": "rsi14", "op": op, "value": value}), F)
    assert list(got) == [eval(f"{x} {op} {value!r}") for x in F["rsi14"]]
```


**`tests/unit/test_tax.py`**

```python
"""The tax rules, checked with examples that you can do by hand."""

from collections import deque
from datetime import date

import pytest
from hypothesis import given
from hypothesis import strategies as st

from scout.common.tax import (
    Books,
    Gains,
    Lot,
    TaxRules,
    add_months,
    gains_of,
    in_words,
    is_long,
    take,
    tax_on,
    tax_year,
)


@pytest.mark.parametrize(
    ("gains", "tax"),
    [
        (Gains(short=100_000), 20_000),
        (Gains(long=125_000), 0),
        (Gains(long=300_000), 21_875),  # 12.5% of 1.75 lakh
        (Gains(short=50_000, long=225_000), 22_500),
        (Gains(short=-50_000, long=225_000), 6_250),  # the loss reduces the long-term gain first
        (Gains(short=50_000, long=-80_000), 10_000),  # a long-term loss does not help a short-term gain
        (Gains(short=-10, long=-10), 0),
    ],
)
def test_one_year_by_hand(gains, tax):
    assert Books().settle(2026, gains) == pytest.approx(tax)


def test_twelve_months_are_still_short():
    bought = date(2025, 1, 10)
    assert not is_long(bought, date(2026, 1, 10)) and is_long(bought, date(2026, 1, 11))
    assert add_months(date(2024, 2, 29), 12) == date(2025, 2, 28) and add_months(
        date(2025, 12, 31), 2
    ) == date(2026, 2, 28)


def test_the_financial_year_begins_in_april():
    assert tax_year(date(2027, 3, 31)) == 2026 and tax_year(date(2027, 4, 1)) == 2027


def test_losses_wait_for_eight_years():
    books = Books()
    assert books.settle(2020, Gains(short=-30_000, long=-20_000)) == 0
    assert books.settle(2021, Gains(short=10_000)) == 0  # 20,000 of the short-term loss are left
    assert books.settle(2028, Gains(short=50_000)) == pytest.approx(30_000 * 0.2)
    assert books.losses == [(2020, True, 20_000)]
    assert books.settle(2029, Gains(long=200_000)) == pytest.approx(
        75_000 * 0.125
    )  # nine years later: too late


def test_the_oldest_shares_are_sold_first():
    lots = deque([Lot(date(2024, 1, 1), 10, 100), Lot(date(2026, 1, 1), 10, 150)])
    sold = take(lots, 15)
    assert [(x.quantity, x.price) for x in sold] == [(10, 100), (5, 150)] and lots[0].quantity == 5
    assert gains_of(sold, 200, date(2026, 6, 1)) == Gains(short=250, long=1000)


def test_a_sale_is_taxed_on_top_of_the_year_so_far():
    assert tax_on(Gains(long=100_000)) == 0
    assert tax_on(Gains(long=100_000), Gains(long=100_000)) == pytest.approx(75_000 * 0.125)
    assert tax_on(Gains(short=-10_000), Gains(short=30_000)) == pytest.approx(-2_000)  # it saves tax


def test_cess_and_the_words_follow_the_numbers():
    rules = TaxRules(cess_pct=4)
    assert Books(rules).settle(0, Gains(short=1000)) == pytest.approx(208)
    assert "20% on gains" in in_words() and "₹1.25 lakh" in in_words() and "4% cess" in in_words(rules)


@given(st.floats(-1e7, 1e7), st.floats(-1e7, 1e7))
def test_never_negative_and_never_above_the_highest_rate(short, long):
    tax = Books().settle(0, Gains(short, long))
    assert 0 <= tax <= max(short, 0) * 0.2 + max(long, 0) * 0.125 + 1e-6
```


**`tests/unit/test_taxed.py`**

```python
"""Following money through a backtest: small cases by hand, and rules that must always hold."""

from datetime import date

import numpy as np
import pandas as pd
import pytest

from scout.screener.stock_test import follow
from scout.screener.taxed import NO_TAX, comparison, follow_money


def ends(n, first=date(2024, 4, 30)):
    return [d.date() for d in pd.date_range(first, periods=n, freq="ME")]


def run(close, targets, *, days=None, amount=100_000, cost=0.0, **kw):
    f = pd.DataFrame(close)
    return follow_money(days or ends(len(f)), f, targets, amount=amount, cost=cost, **kw)


def test_a_quick_gain_pays_a_fifth():
    r = run({"A": [100, 150, 150]}, [["A"], [], []])
    assert (r["value"], r["tax"], r["sold_short_pct"]) == (140_000, 10_000, 100)
    assert r["years"] == [{"year": "2024-25", "short": 50_000, "long": 0, "tax": 10_000}]


def test_a_patient_gain_has_an_allowance():
    r = run({"A": np.linspace(100, 400, 14)}, [["A"]] * 14)
    assert r["sold_short_pct"] == 0 and r["tax"] == round((300_000 - 125_000) * 0.125)


def test_tax_in_april_comes_out_of_the_same_money():
    """Bought in January, sold in February with a gain of 100,000. The 20,000 are gone when April comes, so
    the second doubling starts from 180,000."""
    days = ends(6, date(2025, 1, 31))
    r = run(
        {"A": [100, 200, 200, 200, 200, 200], "B": [50, 50, 50, 50, 100, 100]},
        [["A"], [], [], ["B"], [], []],
        days=days,
    )
    assert [y["tax"] for y in r["years"]] == [20_000, 36_000] and r["value"] == 324_000


def test_a_stock_is_sold_to_pay_if_there_is_no_cash():
    days = ends(6, date(2025, 1, 31))
    r = run(
        {"A": [100, 200, 200, 200, 200, 200], "B": [50.0] * 6},
        [["A"], ["B"], ["B"], ["B"], ["B"], []],
        days=days,
    )
    assert r["value"] == 180_000 and r["years"][0]["tax"] == 20_000


def test_a_newcomer_gets_an_equal_part():
    r = run({"A": [100, 100, 100], "B": [10, 10, 20]}, [["A"], ["A", "B"], []], rules=NO_TAX)
    assert r["value"] == 150_000


def test_without_tax_it_equals_the_simple_calculation():
    rng = np.random.default_rng(3)
    close, hit = 100 * np.exp(np.cumsum(rng.normal(0, 0.08, 60))), rng.random(60) < 0.5
    money = run({"A": close}, [["A"] if h else [] for h in hit], cost=0.0015, rules=NO_TAX)
    assert money["total_pct"] == pytest.approx(follow(close, hit, 0.0015)["rule_total_pct"], abs=0.11)


def test_a_vanished_stock_is_sold_at_its_last_price():
    assert run({"A": [100, 120, np.nan]}, [["A"], ["A"], []], rules=NO_TAX)["value"] == 120_000


def test_tax_never_helps_and_waiting_helps():
    rng = np.random.default_rng(1)
    names = [f"S{i}" for i in range(12)]
    close = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0.012, 0.06, (72, 12)), axis=0)), columns=names)
    busy = [list(rng.choice(names, 4, replace=False)) for _ in range(72)]
    calm = [names[:4]] * 72
    average = list((close.shift(-1) / close - 1).mean(axis=1).iloc[:-1] * 100)
    a, b = (comparison(ends(72), close, t, average, amount=500_000, cost=0.0015) for t in (busy, calm))
    for x in (a, b, {"before": a["held"]["before"], "after": a["held"]["after"]}):
        assert x["after"]["value"] <= x["before"]["value"]
    assert a["sold_short_pct"] > 80 and b["sold_short_pct"] == 0
    assert (
        a["before"]["value"] - a["after"]["value"] >= a["tax"] * 0.9
    )  # the money that is gone also earns nothing
```


**`tests/unit/test_backtest.py`**

```python
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from scout.common.contracts import BacktestRequest, CustomStrategy
from scout.common.rules import as_strategy
from scout.screener.backtest import backtest
from scout.screener.engine import Part, Recipe
from scout_sdk import FIELDS

LOW_RSI = as_strategy(
    "custom_x", CustomStrategy(name="low rsi", rules=[{"field": "rsi14", "op": "<", "value": 50}]), "v1"
)


def market(months: int, edge: float, seed=0) -> list[tuple[date, pd.DataFrame]]:
    """40 stocks. Those with an RSI below 50 return `edge` percent more in the following month."""
    rng = np.random.default_rng(seed)
    price, frames = np.full(40, 100.0), []
    for m in range(months):
        f = pd.DataFrame(np.nan, index=[f"S{i:02d}" for i in range(40)], columns=list(FIELDS))
        f["rsi14"] = rng.uniform(20, 80, 40)
        f["close"], f["turnover_cr_20d"], f["history_sessions"] = price, 100.0, 500.0
        frames.append((date(2020, 1, 1) + timedelta(days=30 * m), f))
        price = price * (1 + rng.normal(0.5, 4, 40) / 100 + (f["rsi14"].to_numpy() < 50) * edge / 100)
    return frames


def run(frames, **kw):
    return backtest(
        Recipe((Part(LOW_RSI, {}),)), frames, BacktestRequest(strategy_id="custom_x", limit=40, **kw)
    )


def test_finds_a_planted_edge():
    r = run(market(60, edge=3), cost_pct_per_trade_side=0)
    assert r["average_monthly_excess_pct"] == pytest.approx(1.5, abs=0.4)  # half the universe has the edge
    assert r["t_statistic"] > 3 and "more than luck" in r["reading"]


def test_pure_noise_is_reported_as_unproven():
    unproven = sum(
        "unproven" in run(market(60, edge=0, seed=s), cost_pct_per_trade_side=0)["reading"] for s in range(20)
    )
    assert unproven >= 19


def test_costs_are_charged_for_replaced_stocks_only():
    frames = market(3, edge=0)
    for _, f in frames:
        f["rsi14"] = [30.0] * 5 + [70.0] * 35  # the same five stocks each month
    free, paid = run(frames, cost_pct_per_trade_side=0), run(frames, cost_pct_per_trade_side=0.5)
    cost = [
        a["picks_return"] - b["picks_return"] for a, b in zip(free["periods"], paid["periods"], strict=True)
    ]
    assert cost == pytest.approx([1.0, 0.0], abs=0.011)


def test_short_tests_are_not_interpreted():
    assert run(market(10, edge=5))["reading"].startswith("Too few")


def test_the_tax_follows_the_picks():
    """New picks every month, so everything is sold within a year. With an edge there is a gain to tax."""
    frames = market(60, edge=2.0)
    recipe = Recipe((Part(LOW_RSI, {}),))
    r = backtest(recipe, frames, BacktestRequest(strategy_id="custom_x", limit=40, amount=100_000))
    t = r["after_tax"]
    assert t["before"]["value"] > t["after"]["value"] > 100_000 and t["tax"] > 0 and t["sold_short_pct"] > 90
    assert t["amount"] == 100_000 and {"year", "short", "long", "tax"} == set(t["years"][0])
    assert t["held"]["after"]["value"] <= t["held"]["before"]["value"]
```


**`tests/unit/test_stock_test.py`**

```python
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from scout.common.contracts import CustomStrategy, StockTestRequest
from scout.common.rules import RuleError, as_strategy
from scout.screener.engine import Part, Recipe
from scout.screener.stock_test import follow, luck, separate, stock_test
from scout_sdk import FIELDS
from tests.helpers import catalogue

LOW_RSI = as_strategy(
    "custom_x", CustomStrategy(name="low rsi", rules=[{"field": "rsi14", "op": "<", "value": 50}]), "v1"
)


def market(months=60, edge=0.0, drift=0.5, seed=0, stay=0.5) -> list[tuple[date, pd.DataFrame]]:
    """Six stocks. A low RSI tends to stay low for a while. In a month that begins with a low RSI, a
    stock returns `edge` percent more."""
    rng = np.random.default_rng(seed)
    names = ["ONE", "TWO", "C", "D", "E", "F"]
    price, low, frames = np.full(6, 100.0), rng.random(6) < 0.4, []
    for m in range(months):
        f = pd.DataFrame(np.nan, index=names, columns=list(FIELDS))
        f.insert(0, "name", names)
        f["rsi14"] = np.where(low, 30.0, 70.0)
        f["close"], f["turnover_cr_20d"], f["history_sessions"] = price, 100.0, 500.0
        frames.append((date(2020, 1, 1) + timedelta(days=30 * m), f))
        price = price * (1 + (rng.normal(drift, 6, 6) + low * edge) / 100)
        low = np.where(rng.random(6) < stay, low, rng.random(6) < 0.4)
    return frames


def run(frames, *symbols, strategy=LOW_RSI, params=None, **kw):
    request = StockTestRequest(strategy_id="x", symbols=list(symbols or ["ONE"]), **kw)
    return stock_test(Recipe((Part(strategy, params or {}),)), frames, request)


def test_finds_planted_timing():
    r = run(market(120, edge=12, seed=1))
    main = r["horizons"][1]
    assert main["separate"] >= 10 and main["average_pct"] > main["usual_pct"] + 3 and main["luck_pct"] <= 5
    assert "better than usual" in r["reading"] and "not a proof" in r["reading"]
    assert "worse than usual" in run(market(120, edge=-12, seed=1))["reading"]


def test_luck_is_rarely_mistaken_for_skill():
    hints = sum("a hint, not a proof" in run(market(60, seed=s))["reading"].lower() for s in range(60))
    assert hints <= 7  # about one in twenty is expected


def test_a_stock_that_simply_rose_earns_no_praise():
    r = run(market(60, drift=4, seed=3))
    main = r["horizons"][1]
    assert main["average_pct"] > 8  # it looks brilliant
    assert abs(main["average_pct"] - main["usual_pct"]) < 4 and "better than usual" not in r["reading"]


def test_few_occasions_are_not_interpreted():
    assert run(market(20, edge=30))["reading"].startswith("Only")


def test_neighbouring_months_are_one_occasion():
    assert [separate([0, 1, 2, 3], gap) for gap in (1, 3, 6)] == [4, 2, 1]
    assert separate([5, 5, 9], 3) == 2 and separate([], 3) == 0


def test_the_pattern_is_compared_with_every_other_position():
    after, hit = np.array([9.0, 1, 1, 1]), np.array([True, False, False, False])
    assert luck([(after, hit)]) == 25  # only one of four positions is as good
    assert luck([(after, ~hit | hit)]) is None and luck([(after, hit & ~hit)]) is None


def test_following_the_rule_by_hand():
    close, hit = np.array([100.0, 110, 55, 110]), np.array([True, False, True, True])
    r = follow(close, hit, cost=0.0)
    # inside for +10%, outside for -50%, inside for +100%
    assert (r["rule_total_pct"], r["hold_total_pct"], r["months_invested"]) == (120.0, 10.0, 2)
    assert (r["rule_worst_fall_pct"], r["hold_worst_fall_pct"]) == (0.0, -50.0)
    paid = follow(close, hit, cost=0.01)  # in, out, in, out: four times 1%
    assert paid["rule_total_pct"] == pytest.approx((2.2 * 0.99**4 - 1) * 100, abs=0.06)
    assert paid["hold_total_pct"] == pytest.approx((1.1 * 0.99**2 - 1) * 100, abs=0.06)


def test_what_is_not_known_yet_stays_empty():
    frames = market(30, seed=2)
    frames[-1][1]["rsi14"] = 30.0  # both match on the last day
    r = run(frames, "ONE", "TWO")
    newest = [o for o in r["occasions"] if o["date"] == r["last"]]
    assert len(newest) == 2 and all(v is None for o in newest for v in o["after"].values())
    counted = [h["matches"] for h in r["horizons"]]
    assert counted == sorted(counted, reverse=True) and counted[0] < len(r["occasions"]) + 1


def test_the_future_does_not_change_past_matches():
    frames = market(30, seed=2)
    before = {(o["date"], o["symbol"]) for o in run(frames[:-5])["occasions"]}
    after = {(o["date"], o["symbol"]) for o in run(frames)["occasions"]}
    assert before == {x for x in after if x[0] <= frames[-6][0]}


def test_strategies_still_see_all_stocks():
    """ "The strongest 20%" is a question about all stocks, also when only one of them is tested."""
    frames = market(12)
    for _, f in frames:
        f["mom_12_1"] = [50, 40, 30, 20, 10, 5]
        f["close"] = f["sma200"] = 100.0
        f["volatility_63d"] = 20.0
    s, settings = catalogue().strategies["momentum_12_1"], {"top_percent": 20}
    assert run(frames, "ONE", strategy=s, params=settings)["stocks"][0]["matches"] == 12
    assert run(frames, "E", strategy=s, params=settings)["stocks"][0]["matches"] == 0


def test_stocks_that_cannot_be_tested_are_named():
    frames = market(30)
    for _, f in frames:
        f.loc["TWO", "history_sessions"] = 100
    r = run(frames, "ONE", "TWO", "NOPE")
    assert [x["symbol"] for x in r["not_tested"]] == ["TWO", "NOPE"] and len(r["stocks"]) == 1
    with pytest.raises(RuleError, match="not in your stock list"):
        run(frames, "NOPE")


def test_costs_and_the_price_line():
    free, paid = run(market(30), cost_pct_per_trade_side=0), run(market(30), cost_pct_per_trade_side=0.5)
    assert free["horizons"][0]["average_pct"] - paid["horizons"][0]["average_pct"] == pytest.approx(
        1, abs=0.02
    )
    assert (
        len(free["prices"]) == 30
        and sum(p["matched"] for p in free["prices"]) == free["stocks"][0]["matches"]
    )
    assert run(market(30), "ONE", "TWO")["prices"] == []


def test_tax_is_shown_beside_the_result():
    r = run(market(60, drift=3), amount=100_000)
    s = r["stocks"][0]
    assert (
        s["hold_after_tax_pct"] < s["hold_total_pct"] and s["rule_after_tax_pct"] <= s["rule_total_pct"] + 0.1
    )
    gain = 100_000 * s["hold_total_pct"] / 100
    assert s["hold_tax"] == pytest.approx((gain - 125_000) * 0.125, rel=0.02)  # one sale, after five years
    assert "12.5%" in r["tax_rules"] and r["amount"] == 100_000
```


**`tests/integration/test_screener.py`**

```python
"""The screener service through its own API, with a real Postgres and a stand-in for market data."""

import json
import os

import httpx
import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://unused")

from scout.common.db import make_pool  # noqa: E402
from scout.common.resilience import UpstreamError  # noqa: E402
from scout.screener import app as service  # noqa: E402
from scout_sdk import FIELDS  # noqa: E402
from tests.helpers import catalogue, cross_section  # noqa: E402
from tests.samples import END, demo_frames  # noqa: E402

pytestmark = pytest.mark.integration


class Market:
    def __init__(self):
        frame = cross_section(demo_frames(40, 700)).reset_index(names="symbol")
        self.rows = json.loads(frame[["symbol", "name", *FIELDS]].to_json(orient="records"))
        self.down = False
        self.quotes, self.accounts, self.news = [], [], []
        self.months, self.month_ends_asked = ["2026-01-30", "2026-02-27", "2026-03-31", "2026-04-30"], 0

    async def request(self, _, path, **kw):
        if self.down:
            raise UpstreamError("marketdata", None, "down")
        if path == "/v1/today":
            return {"quotes": self.quotes, "accounts": self.accounts}
        if path == "/v1/holdings":
            return [{"symbol": "DEMO01", "quantity": 10, "average_price": 100, "last_price": 100}]
        if path == "/v1/news":
            return [n for n in self.news if n["symbol"] in kw["params"]["symbol"]]
        if path == "/v1/features/month-ends":
            self.month_ends_asked += 1
            return self.months
        return {"as_of": END.isoformat(), "rows": self.rows}


@pytest.fixture
async def api(url, monkeypatch):
    market = Market()
    async with make_pool(url("screener")) as pool:
        async with pool.connection() as c:
            await c.execute("truncate runs, custom_strategies")
        monkeypatch.setattr(service, "pool", pool)
        monkeypatch.setattr(service, "market", market)
        monkeypatch.setattr(service, "snapshot", service.Snapshot())
        monkeypatch.setattr(service, "history", service.History())
        monkeypatch.setattr(service.plugins, "current", catalogue())
        headers = {"x-internal-token": service.settings.internal_token}
        transport = httpx.ASGITransport(service.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://screener", headers=headers) as c:
            c.market, c.pool = market, pool
            yield c


async def test_a_screen_is_answered_and_recorded(api):
    r = (await api.post("/v1/screens", json={"strategy_id": "momentum_12_1"})).json()
    assert r["matched"] == len(r["rows"]) > 0 and not r["stale"]
    async with api.pool.connection() as c:
        row = await (await c.execute("select strategy_id, symbols from runs")).fetchone()
    assert row["strategy_id"] == "momentum_12_1" and row["symbols"] == [x["symbol"] for x in r["rows"]]


async def test_a_combination_can_be_saved_run_and_deleted(api):
    parts = [{"strategy_id": "momentum_12_1", "weight": 2}, {"strategy_id": "low_volatility_trend"}]
    body = {"name": "Strong and calm", "parts": parts, "need": 1}
    saved = await api.post("/v1/custom-strategies", json=body)
    assert saved.json() == {"id": "custom_strong_and_calm"}
    assert (await api.post("/v1/custom-strategies", json=body)).status_code == 409
    r = (await api.post("/v1/screens", json={"strategy_id": "custom_strong_and_calm"})).json()
    assert r["strategy_name"] == "Strong and calm" and [p["weight"] for p in r["parts"]] == [2, 1]
    assert (await api.delete("/v1/custom-strategies/custom_strong_and_calm")).status_code == 200


async def test_without_market_data_the_last_copy_is_used_and_marked(api):
    api.market.down = True
    assert (await api.post("/v1/screens", json={"strategy_id": "golden_cross"})).status_code == 502
    api.market.down = False
    await api.post("/v1/screens", json={"strategy_id": "golden_cross"})
    api.market.down = True
    service.snapshot.expire()
    assert (await api.post("/v1/screens", json={"strategy_id": "golden_cross"})).json()["stale"] is True


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"strategy_id": "nope"}, 404),
        ({"strategy_id": "golden_cross", "params": {"within_sessions": -5}}, 422),
        ({"strategy_id": "golden_cross", "extra_rules": [{"field": "nope", "op": "<", "value": 1}]}, 422),
    ],
)
async def test_mistakes_are_explained(api, body, status):
    r = await api.post("/v1/screens", json=body)
    assert r.status_code == status and r.json()["detail"]


async def test_live_prices_and_accounts_can_be_criteria_but_not_in_the_backtest(api):
    rule = {"field": "live_change_pct", "op": ">", "value": 1}
    body = {"strategy_id": "volume_surge", "params": {"min_vol_ratio": 0.01, "min_change_pct": 0}}
    r = await api.post("/v1/screens", json=body | {"extra_rules": [rule]})
    assert r.status_code == 422 and "scripts/live.sh" in r.json()["detail"]
    hit = (await api.post("/v1/screens", json=body)).json()["rows"][0]["symbol"]
    api.market.quotes = [{"symbol": hit, "price": 105, "previous_close": 100, "open": 101}]
    api.market.accounts = [{"symbol": hit, "data": {"acc_pe": 12}}]
    service.snapshot.today_loaded = float("-inf")
    pe = {"field": "acc_pe", "op": "<", "value": 20}
    r = (await api.post("/v1/screens", json=body | {"extra_rules": [rule, pe]})).json()
    assert [x["symbol"] for x in r["rows"]] == [hit]
    assert r["rows"][0]["metrics"]["live_change_pct"] == 5 and r["rows"][0]["metrics"]["acc_pe"] == 12
    r = await api.post("/v1/backtests", json=body | {"extra_rules": [pe]})
    assert r.status_code == 422 and "looking into the future" in r.json()["detail"]


async def test_live_prices_disappear_when_market_data_is_down(api):
    api.market.quotes = [{"symbol": "DEMO02", "price": 105, "previous_close": 100, "open": 101}]
    frame, _, _ = await service.snapshot.get()
    assert frame.at["DEMO02", "live_price"] == 105
    api.market.down = True
    service.snapshot.today_loaded = float("-inf")
    frame, _, _ = await service.snapshot.get()
    assert frame["live_price"].isna().all()


async def test_suggestions(api):
    r = (await api.post("/v1/advice", json={"scope": "best", "limit": 5, "min_turnover_cr": 0})).json()
    assert len(r["rows"]) == 5 and [x["score"] for x in r["rows"]] == sorted(
        (x["score"] for x in r["rows"]), reverse=True
    )
    assert any("SEBI" in n for n in r["notes"]) and any("only prices" in n for n in r["notes"])
    mine = (await api.post("/v1/advice", json={"scope": "holdings"})).json()["rows"]
    assert [x["symbol"] for x in mine] == ["DEMO01"] and mine[0]["held"]["quantity"] == 10
    assert mine[0]["suggestion"] in ("Keep", "Look closer", "Consider selling")


async def test_the_rules_can_be_tested_on_the_past(api):
    r = await api.post("/v1/advice/backtest")
    assert r.status_code == 200 and r.json()["months"] == 3


async def test_chosen_stocks_on_the_past(api):
    body = {"strategy_id": "volume_surge", "params": {"min_vol_ratio": 0.01, "min_change_pct": 0}}
    r = await api.post(
        "/v1/backtests/stocks", json=body | {"symbols": ["DEMO01", "NOPE"], "min_turnover_cr": 0}
    )
    assert r.status_code == 422 and "less than a year" in r.json()["detail"]  # only four months
    api.market.months = [f"{2023 + m // 12}-{m % 12 + 1:02d}-28" for m in range(24)]
    service.history.loaded = float("-inf")
    r = await api.post(
        "/v1/backtests/stocks", json=body | {"symbols": ["DEMO01", "NOPE"], "min_turnover_cr": 0}
    )
    assert r.status_code == 200, r.text
    assert [x["symbol"] for x in r.json()["not_tested"]] == ["NOPE"] and r.json()["stocks"][0][
        "months_tested"
    ] == 24
    pe = {"field": "acc_pe", "op": "<", "value": 20}
    r = await api.post("/v1/backtests/stocks", json=body | {"symbols": ["DEMO01"], "extra_rules": [pe]})
    assert r.status_code == 422 and "looking into the future" in r.json()["detail"]
    r = await api.post("/v1/advice/backtest/stocks", json={"symbols": ["DEMO01"]})
    assert r.status_code == 200 and "Price rules" in r.json()["strategy_name"]


async def test_history_is_loaded_once(api):
    for _ in range(3):
        assert (await api.post("/v1/backtests", json={"strategy_id": "golden_cross"})).status_code == 200
    assert api.market.month_ends_asked == 1
```


```bash
.venv/bin/python -m pytest -q tests/unit/test_rules.py tests/unit/test_backtest.py tests/unit/test_stock_test.py
```

Both backtests are themselves tested in both directions: they must find an advantage that was planted in the data, and they must not find one in pure noise.
