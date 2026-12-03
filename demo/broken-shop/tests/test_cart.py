from decimal import Decimal

from shop.cart import Cart


def test_subtotal():
    cart = Cart()
    cart.add("book", "12.50", qty=2)
    cart.add("pen", "1.99")
    assert cart.subtotal() == Decimal("26.99")


def test_total_without_discount():
    cart = Cart()
    cart.add("book", "20.00")
    assert cart.total() == Decimal("20.00")


def test_total_with_discount():
    cart = Cart(discount_percent=10)
    cart.add("headphones", "200.00")
    assert cart.total() == Decimal("180.00")
