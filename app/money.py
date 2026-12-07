"""Integer-only money handling.

Rule: money is `int` paise, everywhere, always. No floats, no Decimal in the
money path, no rounding at the edges. Rupee strings are parsed once at the
boundary and formatted once at the boundary.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

PAISE_PER_RUPEE = 100


class MoneyError(ValueError):
    """Raised when a rupee value cannot be represented exactly in paise."""


def rupees_to_paise(value: int | str | Decimal) -> int:
    """Parse rupees into whole paise.

    Accepts 40000, "40000", "40000.50", "1,20,000". Sub-paise precision is a
    hard error rather than a silent rounding, because silent rounding is how a
    ledger stops reconciling.
    """
    if isinstance(value, bool):
        raise MoneyError("bool is not an amount")
    if isinstance(value, int):
        return value * PAISE_PER_RUPEE
    if isinstance(value, float):
        raise MoneyError("float amounts are rejected; pass rupees as str/int or paise as int")
    text = str(value).strip().replace(",", "").replace("₹", "").replace("\u20b9", "")
    text = re.sub(r"^(?:rs\.?|inr)\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*(?:rs\.?|inr)$", "", text, flags=re.IGNORECASE).strip()
    if not text:
        raise MoneyError("empty amount")
    # Spoken shorthand: "75k", "1.5 lakh", "2 crore". A traveller says these out
    # loud constantly, so refusing them is a parsing bug, not a safety feature.
    shorthand = re.fullmatch(
        r"([0-9]+(?:\.[0-9]+)?)\s*(k|thousand|thousands|lakh|lakhs|lac|lacs|crore|crores|cr)",
        text.lower(),
    )
    if shorthand:
        unit = shorthand.group(2)
        multiplier = 1_000 if unit in ("k", "thousand", "thousands") else (
            10_000_000 if unit in ("crore", "crores", "cr") else 100_000
        )
        amount = Decimal(shorthand.group(1)) * multiplier
        scaled = amount * PAISE_PER_RUPEE
        if scaled != scaled.to_integral_value():
            raise MoneyError(f"{value!r} has sub-paise precision; amounts must be exact to 0.01")
        if amount <= 0:
            raise MoneyError("amount must be positive")
        return int(scaled)
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise MoneyError(f"not a number: {value!r}") from exc
    if not amount.is_finite():
        raise MoneyError(f"amount must be finite: {value!r}")
    scaled = amount * PAISE_PER_RUPEE
    if scaled != scaled.to_integral_value():
        raise MoneyError(f"{value!r} has sub-paise precision; amounts must be exact to 0.01")
    return int(scaled)


def paise_to_rupees(paise: int) -> Decimal:
    """Exact decimal rupees, for display only."""
    return Decimal(paise) / PAISE_PER_RUPEE


def _group_indian(digits: str) -> str:
    """Group digits the Indian way: 12,34,567."""
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    parts: list[str] = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts + [tail])


def format_inr(paise: int) -> str:
    """Format paise as '₹12,000.00' (or '-₹500.00')."""
    if not isinstance(paise, int) or isinstance(paise, bool):
        raise MoneyError("format_inr expects integer paise")
    sign = "-" if paise < 0 else ""
    whole, frac = divmod(abs(paise), PAISE_PER_RUPEE)
    return f"{sign}\u20b9{_group_indian(str(whole))}.{frac:02d}"


def format_inr_short(paise: int) -> str:
    """Format paise for speech: '₹12,000' when there are no paise, else full."""
    if paise % PAISE_PER_RUPEE == 0:
        sign = "-" if paise < 0 else ""
        return f"{sign}\u20b9{_group_indian(str(abs(paise) // PAISE_PER_RUPEE))}"
    return format_inr(paise)


def split_amount(total_paise: int, parts: int) -> list[int]:
    """Split an amount into `parts` integers that sum exactly to the total."""
    if parts <= 0:
        raise MoneyError("parts must be positive")
    base, remainder = divmod(total_paise, parts)
    return [base + (1 if i < remainder else 0) for i in range(parts)]
