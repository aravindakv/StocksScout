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
