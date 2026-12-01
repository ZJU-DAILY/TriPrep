"""Numeric comparisons for checklist calculations, separate from CSV typing."""

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from fractions import Fraction


_PLAIN_NUMBER = re.compile(
    r"\s*[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\s*"
)

# This is a lexical gate, not permission to use units or missing values.
# The case checklist still decides which representations fit each field.
_GROUPED_MAGNITUDE = (
    r"(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]*)?|\.[0-9]+)"
    r"(?:[eE][+-]?[0-9]+)?"
)
_OUTPUT_NUMBER = re.compile(
    rf"\s*(?:[+-]?{_GROUPED_MAGNITUDE}"
    rf"|(?:[+-]?[$£]\s*|[$£]\s*[+-]?){_GROUPED_MAGNITUDE}"
    rf"|[+-]?{_GROUPED_MAGNITUDE}\s*[$£%])\s*"
)
_MISSING_NUMBER = re.compile(r"\s*(?:null|none|nan|na|n/a|<na>)?\s*", re.IGNORECASE)


def numeric_output_syntax_valid(text: str) -> bool:
    """Check the complete raw cell without parsing or removing characters.

    Plain numbers, well-formed grouping and existing currency/percent forms
    have an explicit grammar. Missing markers proceed to case-specific null
    checks; matching here never makes a value satisfy a case requirement.
    """
    return _OUTPUT_NUMBER.fullmatch(text) is not None or _MISSING_NUMBER.fullmatch(text) is not None


def parse_plain_number(value: object) -> Decimal:
    """Validate an entire plain numeric cell before exact decimal parsing.

    Accept signs, decimal points and scientific notation, without deleting
    units, separators or other characters. Missing-value rules belong to the
    caller; a missing value is never implicitly converted to zero here.
    """
    text = str(value)
    if _PLAIN_NUMBER.fullmatch(text) is None:
        raise ValueError(f"invalid plain number: {value!r}")
    try:
        number = Decimal(text.strip())
    except InvalidOperation as exc:
        raise ValueError(f"invalid plain number: {value!r}") from exc
    if not number.is_finite():
        raise ValueError(f"nonfinite plain number: {value!r}")
    return number


def calculation_equal(actual, expected) -> bool:
    """Allow an inclusive absolute error of 1e-6, not display rounding.

    Copied values, identifiers, integer counts and flags must use exact comparison.
    """
    return floating_calculation_equal(actual, expected)


def floating_calculation_equal(actual, expected) -> bool:
    """Compare with an inclusive absolute error of 1e-6 in the field's units.

    This is not a display-rounding rule. Copies, keys, counts, flags and exact
    monetary sums/products must not use it. Compare the exact rational error
    without inheriting the process-wide Decimal arithmetic precision.
    """
    try:
        observed = actual if isinstance(actual, Fraction) else Fraction(parse_plain_number(actual))
        required = expected if isinstance(expected, Fraction) else Fraction(parse_plain_number(expected))
    except (TypeError, ValueError):
        return False
    return abs(observed - required) <= Fraction("1e-6")


def rounded_display_equal(actual, expected) -> bool:
    """Use only when the requirement explicitly permits rounded display."""
    try:
        a = parse_plain_number(actual)
        e = parse_plain_number(expected)
    except (TypeError, ValueError):
        return False
    if calculation_equal(a, e):
        return True
    # Scientific notation must not authorize rounding away whole-number digits.
    quantum = Decimal(1).scaleb(min(a.as_tuple().exponent, 0))
    with localcontext() as context:
        context.prec = max(100, len(e.as_tuple().digits) + abs(e.as_tuple().exponent) + 10)
        try:
            return any(a == e.quantize(quantum, rounding=mode)
                       for mode in (ROUND_HALF_UP, ROUND_HALF_EVEN))
        except InvalidOperation:
            return False


def exact_integer(value) -> int:
    number = parse_plain_number(value)
    if number != number.to_integral_value():
        raise ValueError(f"not a finite integer: {value!r}")
    return int(number)


def rounded_amount_equal(actual, expected, places: int, *, rounding=ROUND_HALF_UP, allow_exact=False) -> bool:
    """Compare a monetary amount using the case's explicit decimal-place rule.

    Expected values must come from exact decimal or rational arithmetic. Rounding
    is performed on the rational value, independent of the Decimal context. This
    function adds no floating-point tolerance; callers choose the case-specific
    precision, tie rule, and whether an unrounded exact amount is also allowed.
    """
    if type(places) is not int or places < 0:
        raise ValueError('places must be a nonnegative integer')
    if rounding not in (ROUND_HALF_UP, ROUND_HALF_EVEN):
        raise ValueError('unsupported monetary rounding rule')
    if isinstance(expected, float):
        raise TypeError('expected monetary values must not be computed as floats')
    try:
        a = parse_plain_number(actual)
    except (TypeError, ValueError):
        return False
    value = expected if isinstance(expected, Fraction) else Fraction(parse_plain_number(expected))
    observed = Fraction(a)
    if allow_exact and observed == value:
        return True
    scale = 10 ** places
    quotient, remainder = divmod(abs(value.numerator) * scale, value.denominator)
    doubled = remainder * 2
    if doubled > value.denominator or (doubled == value.denominator and (rounding == ROUND_HALF_UP or quotient % 2)):
        quotient += 1
    if value < 0:
        quotient = -quotient
    return observed == Fraction(quotient, scale)
