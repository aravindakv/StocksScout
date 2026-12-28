"""What tax would a sale cost, and would waiting make it cheaper?

Kite tells the average price of a holding but not when you bought it, and the tax depends on that. The
dates come from the tradebook that you import. If the shares bought and not yet sold there do not add
up to what you hold, for example after a split or because a file is missing, the dates are not used and
the answer names both cases instead of guessing.
"""

from collections import deque
from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any

from scout.common.tax import (
    RULES,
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
    year_name,
)

WORTH_WAITING_DAYS = 90
SAME_QUANTITY = 1e-6
SAME_PRICE = 0.01  # the average price in the tradebook and at Kite may differ by 1%


def replay(
    trades: list[dict[str, Any]], today: date, rules: TaxRules = RULES
) -> tuple[dict[str, deque[Lot]], Gains, set[str]]:
    """Goes through your trades. Returns the shares that are left, with their dates; the gains of this
    financial year so far; and the stocks of which more was sold than bought in the files."""
    lots: dict[str, deque[Lot]] = {}
    made, unclear = Gains(), set[str]()
    for t in trades:
        symbol, day, n, price = t["symbol"], date.fromisoformat(str(t["day"])), t["quantity"], t["price"]
        mine = lots.setdefault(symbol, deque())
        if t["side"] == "buy":
            mine.append(Lot(day, n, price))
            continue
        sold = take(mine, n)
        if sum(x.quantity for x in sold) < n - SAME_QUANTITY:
            unclear.add(symbol)
        if tax_year(day) == tax_year(today):
            made = made.plus(gains_of(sold, price, day, rules))
    return lots, made, unclear


def known(lots: deque[Lot], holding: Mapping[str, Any]) -> bool:
    n = sum(x.quantity for x in lots)
    if not n or abs(n - holding["quantity"]) > SAME_QUANTITY:
        return False
    paid = sum(x.quantity * x.price for x in lots) / n
    return abs(paid / holding["average_price"] - 1) <= SAME_PRICE if holding["average_price"] else False


def estimate(
    wanted: Mapping[str, float],
    price: Mapping[str, float],
    holdings: Mapping[str, Mapping[str, Any]],
    trades: list[dict[str, Any]],
    today: date,
    rules: TaxRules = RULES,
) -> dict[str, Any]:
    lots, made, unclear = replay(trades, today, rules)
    lines, short_case, long_case = [], Gains(), Gains()
    for symbol, quantity in wanted.items():
        h, p = holdings[symbol], price[symbol]
        mine = lots.get(symbol, deque())
        if dated := known(mine, h):
            sold = take(deque(mine), quantity)
            g = gains_of(sold, p, today, rules)
            low = high = g
            still_short = [x for x in sold if not is_long(x.bought, today, rules)]
        else:
            gain = (p - h["average_price"]) * quantity
            high, low, still_short = Gains(short=gain), Gains(long=gain), []
        short_case, long_case = short_case.plus(high), long_case.plus(low)
        lines.append(
            {
                "symbol": symbol,
                "quantity": quantity,
                "gain": round((high.short + high.long), 2),
                "dates_known": dated,
                "short_quantity": round(sum(x.quantity for x in still_short), 4) if dated else None,
                "tax": round(tax_on(high, made, rules)),
                "tax_if_long": None if dated else round(tax_on(low, made, rules)),
                "wait": waiting(sold, still_short, p, made, today, rules) if dated else None,
            }
        )
    tax, best = tax_on(short_case, made, rules), tax_on(long_case, made, rules)
    all_dated = all(x["dates_known"] for x in lines)
    return {
        "year": year_name(tax_year(today)),
        "rules": in_words(rules),
        "tax": round(tax),
        "tax_if_long": None if all_dated else round(best),
        "gain": round(short_case.short + short_case.long, 2),
        "made_this_year": {"short": round(made.short), "long": round(made.long)},
        "trades_known": bool(trades),
        "incomplete": sorted(unclear),
        "lines": lines,
    }


def waiting(
    sold: list[Lot], still_short: list[Lot], price: float, made: Gains, today: date, rules: TaxRules
) -> dict[str, Any] | None:
    """The day from which the whole sale counts as long-term, if it is near and saves something. In a new
    financial year the ₹1.25 lakh begin again, so the gains made so far count only within this one."""
    if not still_short:
        return None
    day = max(add_months(x.bought, rules.long_after_months) for x in still_short) + timedelta(days=1)
    if (day - today).days > WORTH_WAITING_DAYS:
        return None
    before = made if tax_year(day) == tax_year(today) else Gains()
    saves = tax_on(gains_of(sold, price, today, rules), made, rules) - tax_on(
        gains_of(sold, price, day, rules), before, rules
    )
    return {"until": day, "saves": round(saves)} if saves >= 1 else None
