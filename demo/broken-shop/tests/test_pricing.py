from decimal import Decimal

import pytest

from shop.pricing import apply_discount, to_money


def test_to_money_rounds_half_up():
    assert to_money("2.345") == Decimal("2.35")


def test_discount_rejects_bad_percent():
    with pytest.raises(ValueError):
        apply_discount(Decimal("10"), 120)
