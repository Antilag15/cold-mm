"""Money arithmetic. Integers of base units on chain, integer cents in USD,
Decimal in between - never a float.

A float cannot hold 0.1, and an 18-decimal token amount does not fit in a
float's 53-bit mantissa at all, so every conversion here is exact or rounds
in an explicitly chosen direction.
"""
from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext

CENTS = Decimal("0.01")
MAX_USD = Decimal(10) ** 12      # sanity bound; MAX_DEAL_USD is the real limit


class AmountError(ValueError):
    """User-facing: the message is shown as-is."""


def _decimal(value) -> Decimal:
    if isinstance(value, Decimal):
        out = value
    elif isinstance(value, bool):
        raise AmountError("Enter a number.")
    elif isinstance(value, int):
        out = Decimal(value)
    elif isinstance(value, float):
        # JSON numbers arrive as floats; their shortest repr ("100.59") is the
        # number the person typed, so go through str rather than the binary value.
        out = Decimal(repr(value))
    else:
        text = str(value or "").strip().replace(",", "").replace("$", "").replace("_", "")
        try:
            out = Decimal(text)
        except (InvalidOperation, ValueError):
            raise AmountError("Enter a number, for example 100.50") from None
    if not out.is_finite():
        raise AmountError("Enter a real number.")
    return out


# ------------------------------------------------------------ base units --
def to_units(value, decimals: int) -> int:
    """'1.5' with 8 decimals -> 150000000. Rejects more precision than the
    asset has instead of silently rounding someone's money."""
    amount = _decimal(value)
    scaled = amount.scaleb(decimals)
    if scaled != scaled.to_integral_value():
        raise AmountError(f"At most {decimals} decimal places.")
    return int(scaled)


def from_units(units: int, decimals: int) -> Decimal:
    return Decimal(int(units)).scaleb(-decimals)


def format_units(units, decimals: int, min_dp: int = 0) -> str:
    """Exact decimal string, trailing zeros trimmed down to `min_dp` places:
    150000000 (8) -> '1.5', 100000000000000000000 (18) -> '100'."""
    units = int(units or 0)
    sign = "-" if units < 0 else ""
    whole, frac = divmod(abs(units), 10 ** decimals) if decimals else (abs(units), 0)
    frac_text = f"{frac:0{decimals}d}".rstrip("0") if decimals else ""
    if len(frac_text) < min_dp:
        frac_text = frac_text.ljust(min(min_dp, decimals), "0")
    return f"{sign}{whole}" + (f".{frac_text}" if frac_text else "")


def parse_units(value) -> int:
    """A base-unit count stored as text in the database."""
    try:
        return int(str(value or "0"))
    except (TypeError, ValueError):
        return 0


# ------------------------------------------------------------------- USD --
def parse_usd(value) -> int:
    """User input in dollars -> integer cents. NaN, infinity, negative
    numbers and fractions of a cent are refused, not rounded."""
    amount = _decimal(value)
    if amount < 0:
        raise AmountError("The amount cannot be negative.")
    if amount > MAX_USD:
        raise AmountError("That amount is far too large.")
    cents = amount * 100
    if cents != cents.to_integral_value():
        raise AmountError("Use at most two decimal places, for example 100.59")
    return int(cents)


def cents_to_decimal(cents: int) -> Decimal:
    return (Decimal(int(cents or 0)) / 100).quantize(CENTS)


def format_usd(cents) -> str:
    return f"${cents_to_decimal(cents or 0):,.2f}"


def usd_to_units(cents: int, price_usd: Decimal, decimals: int, invoice_decimals: int) -> int:
    """How much of an asset to invoice for `cents`, rounded UP to
    `invoice_decimals` so the receiver is never short by a rounding step."""
    if price_usd is None or price_usd <= 0:
        raise AmountError("No price is available for this asset.")
    invoice_decimals = min(invoice_decimals, decimals)
    with localcontext() as ctx:
        ctx.prec = 60
        amount = (Decimal(int(cents)) / 100) / Decimal(price_usd)
        step = Decimal(1).scaleb(-invoice_decimals)
        rounded = amount.quantize(step, rounding=ROUND_CEILING)
        return int(rounded.scaleb(decimals))


def units_to_cents(units: int, decimals: int, price_usd: Decimal | None) -> int | None:
    if price_usd is None or price_usd <= 0:
        return None
    with localcontext() as ctx:
        ctx.prec = 60
        usd = from_units(units, decimals) * Decimal(price_usd)
        return int((usd * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def percent_of(units: int, percent: Decimal) -> int:
    """floor(units * percent / 100): fees round in the payer's favour."""
    with localcontext() as ctx:
        ctx.prec = 80
        value = Decimal(int(units)) * Decimal(percent) / 100
        return int(value.to_integral_value(rounding=ROUND_DOWN))
