"""Shopping cart."""
from dataclasses import dataclass, field
from decimal import Decimal

from .pricing import apply_discount, to_money


@dataclass
class Item:
    name: str
    price: Decimal
    qty: int = 1


@dataclass
class Cart:
    items: list[Item] = field(default_factory=list)
    discount_percent: int = 0

    def add(self, name: str, price, qty: int = 1) -> None:
        self.items.append(Item(name, to_money(price), qty))

    def subtotal(self) -> Decimal:
        return to_money(sum((i.price * i.qty for i in self.items), Decimal("0")))

    def total(self) -> Decimal:
        return apply_discount(self.subtotal(), self.discount_percent)
