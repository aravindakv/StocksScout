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
