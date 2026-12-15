"""Rupee amount parsing and simple money arithmetic. ``Decimal`` only; ``None`` when unsure."""

import re
from decimal import ROUND_HALF_UP, Decimal

_PAISE = Decimal("0.01")
_NUMBER = r"(?:\d{1,2}(?:,\d{2})*,\d{3}|\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,4})?"
_AMOUNT = re.compile(
    rf"(?:(?:inr|rs\.?|₹)\s*)?({_NUMBER})\s*(lakhs?|lacs?|crores?|cr)?\s*(?:/-)?",
    re.ASCII | re.IGNORECASE,
)
_UNITS = {"lakh": Decimal(100_000), "lac": Decimal(100_000), "crore": Decimal(10_000_000)}
_MAX_LEN = 40


def parse_inr_amount(text: str) -> Decimal | None:
    """Parse "INR 7,50,000", "Rs. 5 lakh", "₹ 1.5 crore", "5,00,000/-" or plain digits."""
    if not isinstance(text, str):
        return None
    s = text.strip()
    if not s or len(s) > _MAX_LEN:
        return None
    m = _AMOUNT.fullmatch(s)
    if m is None:
        return None
    value = Decimal(m[1].replace(",", ""))
    unit = m[2]
    if unit:
        u = unit.lower()
        key = "crore" if u.startswith("cr") else "lakh" if u.startswith("lakh") else "lac"
        value *= _UNITS[key]
    return value


def _ok(value: Decimal | None) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value >= 0


def remaining_sum_insured(
    sum_insured: Decimal | None, claimed_so_far: Decimal | None
) -> Decimal | None:
    """Sum insured left after earlier claims, never below zero; ``None`` if either is unknown."""
    if not _ok(sum_insured) or not _ok(claimed_so_far):
        return None
    assert sum_insured is not None and claimed_so_far is not None
    return max(sum_insured - claimed_so_far, Decimal(0))


def copay_share(
    amount: Decimal | None, copay_percent: Decimal | None
) -> tuple[Decimal, Decimal] | None:
    """Split ``amount`` into (insurer share, user share) at ``copay_percent`` (0 to 100).

    Both are rounded to paise and always add up to the amount rounded to paise.
    """
    if not _ok(amount) or not _ok(copay_percent):
        return None
    assert amount is not None and copay_percent is not None
    if copay_percent > 100:
        return None
    total = amount.quantize(_PAISE, rounding=ROUND_HALF_UP)
    user = (total * copay_percent / Decimal(100)).quantize(_PAISE, rounding=ROUND_HALF_UP)
    return total - user, user
