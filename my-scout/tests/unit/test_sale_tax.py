from datetime import date

from scout.orders.sale_tax import estimate

TODAY = date(2026, 12, 28)


def trade(symbol, day, n, price, side="buy"):
    return {"symbol": symbol, "day": day, "side": side, "quantity": n, "price": price}


def ask(trades, *, quantity=10, have=10, average=100, price=200, symbol="A"):
    holdings = {symbol: {"symbol": symbol, "quantity": have, "average_price": average}}
    return estimate({symbol: quantity}, {symbol: price}, holdings, trades, TODAY)


def test_known_dates_give_one_answer():
    r = ask([trade("A", "2026-06-01", 10, 100)])
    assert (r["tax"], r["tax_if_long"], r["lines"][0]["short_quantity"]) == (200, None, 10)
    assert ask([trade("A", "2024-06-01", 10, 100)])["tax"] == 0  # long-term, and below the allowance


def test_without_trades_both_cases_are_named():
    r = ask([], price=20_000, average=100)
    assert (r["tax"], r["tax_if_long"], r["trades_known"]) == (
        39_800,
        round((199_000 - 125_000) * 0.125),
        False,
    )


def test_dates_are_not_used_if_the_trades_do_not_add_up():
    split = [trade("A", "2024-06-01", 5, 200)]  # 5 shares became 10
    assert not ask(split)["lines"][0]["dates_known"]
    assert not ask([trade("A", "2024-06-01", 10, 150)])["lines"][0]["dates_known"]  # another average price
    assert ask([trade("A", "2024-06-01", 10, 100.5)])["lines"][0]["dates_known"]


def test_gains_of_this_year_use_up_the_allowance_first():
    trades = [
        trade("B", "2024-01-01", 100, 1000),
        trade("B", "2026-05-01", 100, 2250, "sell"),  # exactly ₹1.25 lakh, long-term
        trade("A", "2024-06-01", 10, 100),
    ]
    r = ask(trades)
    assert r["made_this_year"] == {"short": 0, "long": 125_000} and r["tax"] == 125  # 12.5% of 1,000


def test_waiting_is_suggested_only_if_it_is_near_and_saves():
    near, far = ask([trade("A", "2026-01-20", 10, 100)]), ask([trade("A", "2026-06-01", 10, 100)])
    assert near["lines"][0]["wait"] == {"until": date(2027, 1, 21), "saves": 200}
    assert far["lines"][0]["wait"] is None
    assert ask([trade("A", "2026-01-20", 10, 100)], price=90)["lines"][0]["wait"] is None  # a loss


def test_a_loss_lowers_the_tax():
    trades = [
        trade("B", "2026-05-01", 10, 100), trade("B", "2026-06-01", 10, 300, "sell"), trade("A", "2026-06-01", 10, 100),
    ]  # fmt: skip
    assert ask(trades, price=50)["tax"] == -100


def test_sales_without_a_purchase_are_reported():
    assert ask([trade("C", "2026-05-01", 5, 100, "sell")])["incomplete"] == ["C"]
