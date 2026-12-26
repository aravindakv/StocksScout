"""Splits an amount of money over a list of stocks. Arithmetic, not advice: it does not know which
stock is better, only how to divide the money by a rule that you choose.

  equal   the same amount for each stock
  calm    more for stocks that swing less, so that each contributes about the same movement
  fit     more for stocks with a higher fit from a combination of strategies
"""

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

MAX_SHARE_OF_TURNOVER = 0.01  # an order above 1% of a day's trading would move the price


@dataclass(frozen=True)
class Candidate:
    symbol: str
    name: str
    close: float
    tick_size: float
    volatility: float | None  # annualised, %
    turnover_cr: float
    fit: float | None = None
    held_value: float = 0.0


@dataclass
class Line:
    symbol: str
    name: str
    last_close: float
    limit_price: float
    quantity: int
    value: float
    share_pct: float
    note: str


def limit_price(close: float, buffer_pct: float, tick: float) -> Decimal:
    """The most you would pay per share: close plus buffer, rounded down to a price the exchange accepts."""
    step = Decimal(str(tick))
    raw = Decimal(str(close)) * (1 + Decimal(str(buffer_pct)) / 100)
    return max(step, (raw / step).to_integral_value(ROUND_FLOOR) * step)


def lowest_price(price: float | Decimal, buffer_pct: float, tick: float) -> Decimal:
    """The least you would accept per share: price minus buffer, rounded up to a valid price."""
    step = Decimal(str(tick))
    raw = Decimal(str(price)) * (1 - Decimal(str(buffer_pct)) / 100)
    return max(step, (raw / step).to_integral_value(ROUND_CEILING) * step)


def stop_prices(price: float, stop_pct: float, buffer_pct: float, tick: float) -> tuple[Decimal, Decimal]:
    """Trigger and limit of a stop-loss. The limit lies below the trigger, so that the sale still
    works when the price falls quickly."""
    step = Decimal(str(tick))
    raw = Decimal(str(price)) * (1 - Decimal(str(stop_pct)) / 100)
    trigger = max(step * 2, (raw / step).to_integral_value(ROUND_FLOOR) * step)
    limit = (trigger * (1 - Decimal(str(buffer_pct)) / 100) / step).to_integral_value(ROUND_FLOOR) * step
    return trigger, max(step, min(limit, trigger - step))


def weights(stocks: list[Candidate], method: str) -> list[float]:
    if method == "equal":
        return [1.0] * len(stocks)
    if method == "calm":
        if any(not s.volatility for s in stocks):
            raise ValueError("volatility is missing for a stock, so 'calm' cannot be used")
        return [1 / s.volatility for s in stocks if s.volatility]
    if any(s.fit is None for s in stocks):
        raise ValueError("'fit' needs the result of a combination of strategies")
    return [max(s.fit or 0.0, 1.0) for s in stocks]


def capped_shares(raw: list[float], cap: float) -> list[float]:
    """Shares that add up to 1 with none above the cap. What a capped stock gives up goes to the
    others in proportion. If all are capped, the rest of the money stays unspent."""
    share, free = [0.0] * len(raw), set(range(len(raw)))
    while free:
        left, total = 1 - sum(share), sum(raw[i] for i in free)
        over = {i for i in free if left * raw[i] / total >= cap - 1e-12}
        if not over:
            for i in free:
                share[i] = left * raw[i] / total
            break
        for i in over:
            share[i] = cap
        free -= over
        if 1 - sum(share) <= 1e-12:
            break
    return share


def allocate(
    stocks: list[Candidate], amount: float, method: str, max_share_pct: float, buffer_pct: float
) -> tuple[list[Line], list[str]]:
    share = capped_shares(weights(stocks, method), min(1.0, max_share_pct / 100))
    price = [float(limit_price(s.close, buffer_pct, s.tick_size)) for s in stocks]
    ceiling = [min(amount * max_share_pct / 100, s.turnover_cr * 1e7 * MAX_SHARE_OF_TURNOVER) for s in stocks]
    target = [min(amount * w, c) for w, c in zip(share, ceiling, strict=True)]
    quantity = [int(t / p + 1e-9) for t, p in zip(target, price, strict=True)]
    # Whole shares leave money over. Spend it one share at a time where the target is missed by most.
    while True:
        spent = sum(q * p for q, p in zip(quantity, price, strict=True))
        room = [
            i for i in range(len(stocks))
            if spent + price[i] <= amount and (quantity[i] + 1) * price[i] <= ceiling[i]
            and quantity[i] * price[i] < target[i]
        ]  # fmt: skip
        if not room:
            break
        quantity[max(room, key=lambda i: (target[i] - quantity[i] * price[i], -i))] += 1
    lines = []
    for i, s in enumerate(stocks):
        notes = []
        if quantity[i] == 0:
            notes.append("one share costs more than this stock's part")
        elif target[i] < amount * share[i] - 1:
            notes.append("limited to 1% of its average daily trading")
        if s.held_value > 0:
            notes.append(f"you hold ₹{s.held_value:,.0f} of it already")
        value = quantity[i] * price[i]
        lines.append(
            Line(s.symbol, s.name, s.close, price[i], quantity[i], round(value, 2), round(value / amount * 100, 1),
                 "; ".join(notes))
        )  # fmt: skip
    remarks = []
    if len(stocks) * max_share_pct < 100:
        remarks.append(
            f"With at most {max_share_pct:g}% per stock, {len(stocks)} stocks can use "
            f"{len(stocks) * max_share_pct:g}% of the amount. The rest stays unspent."
        )
    if len(stocks) < 5:
        remarks.append("With fewer than five stocks, a single bad one weighs heavily.")
    return lines, remarks
