"""Price helpers."""
from decimal import ROUND_HALF_UP, Decimal


def to_money(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def apply_discount(price: Decimal, percent: int) -> Decimal:
    """Take `percent` % off `price`."""
    if not 0 <= percent <= 100:
        raise ValueError("percent must be between 0 and 100")
    return to_money(price - percent)
