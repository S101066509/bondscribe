"""Exact bounded Decimal values; display padding never rounds authority."""

from decimal import Decimal


def decimal_text(value, minimum=None, maximum=None):
    if isinstance(value, bool) or len(str(value)) > 128:
        raise ValueError("decimal")
    number = Decimal(str(value))
    if (
        not number.is_finite()
        or (minimum is not None and number < minimum)
        or (maximum is not None and number > maximum)
    ):
        raise ValueError("decimal")
    if number.is_zero():
        return "0.00"
    digits = number.as_tuple()
    fraction = max(0, -digits.exponent)
    # Do not expand arbitrarily large exponents or silently round unsupported precision.
    if fraction > 18 or number.adjusted() > 18 or len(digits.digits) > 38:
        raise ValueError("decimal precision")
    whole, _, decimal = format(number, "f").partition(".")
    decimal = decimal.rstrip("0").ljust(2, "0")
    return whole + "." + decimal
