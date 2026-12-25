"""Money helpers. Integer cents everywhere it is stored; Decimal when parsing; never float arithmetic."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

_CENT = Decimal("0.01")


def to_cents(value: str | int | Decimal | float) -> int:
    """'28450.00' -> 2845000. Rejects more than 2 decimal places, NaN and infinity.

    Floats are accepted only for the pipeline's float amounts (until M3) and go through str() first,
    so 182.4 becomes Decimal('182.4'), not its binary approximation.
    """
    if isinstance(value, bool):
        raise ValueError("amount must be a number, not a bool")
    try:
        d = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    except (InvalidOperation, TypeError) as e:
        raise ValueError(f"not an amount: {value!r}") from e
    if not d.is_finite():
        raise ValueError(f"not an amount: {value!r}")
    if d != d.quantize(_CENT):
        raise ValueError(f"more than 2 decimal places: {value!r}")
    return int(d.quantize(_CENT) * 100)


def from_cents(cents: int) -> Decimal:
    return (Decimal(cents) / 100).quantize(_CENT)


def display(cents: int, currency: str = "SGD", whole: bool = False) -> str:
    """Customer-facing amount (UI P4, owner): 10643 -> 'S$106.43'; whole=True -> 'S$10,000' (limits);
    other currencies keep their code: 'USD 1,234.56'. Payload amounts use fmt() instead."""
    d = from_cents(cents)
    num = f"{d:,.0f}" if whole else f"{d:,.2f}"
    return f"S${num}" if (currency or "SGD") == "SGD" else f"{currency} {num}"


def fmt(cents: int) -> str:
    """2845000 -> '28450.00' (the payload string form)."""
    return f"{from_cents(cents):.2f}"
