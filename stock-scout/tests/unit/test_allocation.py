from dataclasses import replace
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from scout.orders.allocation import (
    Candidate,
    allocate,
    capped_shares,
    limit_price,
    lowest_price,
    stop_prices,
)


def stock(symbol="A", close=100.0, vol=20.0, turnover=1000.0, fit=None, held=0.0, tick=0.05):
    return Candidate(symbol, symbol, close, tick, vol, turnover, fit, held)


def shares(stocks, amount=100_000, method="equal", cap=100, buffer=0.0):
    lines, _ = allocate(stocks, amount, method, cap, buffer)
    return [x.quantity for x in lines]


def test_equal_split_by_hand():
    assert shares([stock("A", 100), stock("B", 250)], 1000) == [5, 2]


def test_calm_gives_more_to_the_calmer_stock():
    """Volatility 10 and 30: weights 1/10 and 1/30, so three quarters and one quarter."""
    assert shares([stock("A", 10, vol=10), stock("B", 10, vol=30)], 10_000, "calm") == [750, 250]


def test_fit_is_proportional():
    assert shares([stock("A", 10, fit=80), stock("B", 10, fit=20)], 10_000, "fit") == [800, 200]


def test_cap_redistributes_and_leaves_the_rest_unspent():
    assert capped_shares([8, 1, 1], 0.5) == pytest.approx([0.5, 0.25, 0.25])
    lines, notes = allocate([stock("A"), stock("B")], 100_000, "equal", 25, 0)
    assert [x.share_pct for x in lines] == [25, 25] and "stays unspent" in notes[0]


def test_leftover_money_buys_single_shares_where_most_is_missing():
    assert shares([stock("A", 300), stock("B", 300), stock("C", 300)], 1000) == [1, 1, 1]
    assert shares([stock("A", 60), stock("B", 60)], 180) == [2, 1]  # 90 each: one share each, then one more


def test_unaffordable_and_thinly_traded_stocks_are_explained():
    lines, _ = allocate(
        [stock("A", 90_000), stock("B", 10, turnover=0.1), stock("C", held=5000)], 30_000, "equal", 100, 0
    )
    assert lines[0].quantity == 0 and "costs more" in lines[0].note
    assert lines[1].value == 10_000 and lines[1].value <= 0.1e7 * 0.01 + 1e-6
    assert "you hold ₹5,000" in lines[2].note


def test_missing_figures_are_refused_not_guessed():
    with pytest.raises(ValueError, match="volatility"):
        shares([stock(vol=None)], method="calm")
    with pytest.raises(ValueError, match="combination"):
        shares([stock()], method="fit")


@pytest.mark.parametrize(
    ("close", "buffer", "tick", "expected"),
    [
        (100, 0.5, 0.05, "100.50"),
        (99.99, 0.5, 0.05, "100.45"),
        (1234.5, 1, 1, "1246"),
        (0.07, 0, 0.05, "0.05"),
    ],
)
def test_limit_price_is_a_valid_price_and_never_above_the_buffer(close, buffer, tick, expected):
    assert limit_price(close, buffer, tick) == Decimal(expected)


numbers = st.lists(
    st.tuples(st.floats(1, 50_000), st.floats(5, 120), st.floats(0.5, 5000), st.floats(1, 100)),
    min_size=1,
    max_size=20,
)


@given(numbers, st.floats(1000, 5_000_000), st.sampled_from(["equal", "calm", "fit"]), st.floats(2, 100))
def test_never_spends_too_much(rows, amount, method, cap):
    stocks = [stock(f"S{i}", c, v, t, f) for i, (c, v, t, f) in enumerate(rows)]
    lines, _ = allocate(stocks, amount, method, cap, 0.5)
    assert sum(x.quantity * x.limit_price for x in lines) <= amount * (1 + 1e-9)
    for x, s in zip(lines, stocks, strict=True):
        assert x.quantity >= 0
        assert x.quantity * x.limit_price <= min(amount * cap / 100, s.turnover_cr * 1e5) * (1 + 1e-9)


def test_the_lowest_selling_price_is_valid_and_never_below_the_buffer():
    assert lowest_price(100, 0.5, 0.05) == Decimal("99.50") and lowest_price(33.33, 1, 0.05) == Decimal(
        "33.00"
    )


@pytest.mark.parametrize(
    ("price", "stop", "buffer", "tick"), [(100, 10, 2, 0.05), (1234.5, 7.5, 0, 0.1), (3, 1, 0, 0.01)]
)
def test_stop_loss_prices_are_valid_and_in_order(price, stop, buffer, tick):
    trigger, limit = stop_prices(price, stop, buffer, tick)
    assert 0 < limit < trigger < price and all(x % Decimal(str(tick)) == 0 for x in (trigger, limit))
    assert float(trigger) == pytest.approx(price * (1 - stop / 100), abs=tick)


def test_a_sector_has_its_own_limit():
    assert capped_shares([1, 1, 1, 1], 1, ["IT", "IT", "IT", "Power"], 0.4) == pytest.approx(
        [0.4 / 3] * 3 + [0.4]
    )
    assert capped_shares([1, 1], 1, ["IT", "IT"], 0.4) == pytest.approx([0.2, 0.2])  # the rest stays unspent
    assert capped_shares([1, 1], 1, ["", ""], 0.4) == pytest.approx([0.5, 0.5])  # not known, so not limited
    stocks = [replace(stock(n), sector=s) for n, s in (("A", "IT"), ("B", "IT"), ("C", "Power"), ("D", ""))]
    lines, notes = allocate(stocks, 100_000, "equal", 50, 0, 30)
    assert sum(x.value for x in lines[:2]) <= 30_000 and lines[2].value <= 30_000 and lines[3].value > 30_000
    assert any("Held back to 30%" in n and "IT" in n for n in notes) and any("not known" in n for n in notes)


@given(
    st.lists(st.tuples(st.floats(0.01, 100), st.sampled_from(["", "a", "b", "c"])), min_size=1, max_size=20),
    st.floats(0.02, 1),
    st.floats(0.02, 1),
)
def test_no_limit_is_ever_broken(rows, cap, group_cap):
    raw, groups = [r for r, _ in rows], [g for _, g in rows]
    share = capped_shares(raw, cap, groups, group_cap)
    assert sum(share) <= 1 + 1e-9 and all(0 <= x <= cap + 1e-9 for x in share)
    totals = {g: sum(x for x, n in zip(share, groups, strict=True) if n == g) for g in set(groups)}
    assert all(t <= group_cap + 1e-9 for g, t in totals.items() if g)
    if sum(share) < 1 - 1e-6:  # money is left only if everybody has reached a limit
        assert all(
            x >= cap - 1e-6 or (g and totals[g] >= group_cap - 1e-6)
            for x, g in zip(share, groups, strict=True)
        )
