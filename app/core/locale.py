"""India locale, timezone, and exact INR monetary utilities.

Financial amounts are represented exclusively as integer minor units (paise)
or ``decimal.Decimal`` values. Floating-point values are explicitly rejected
to prevent binary rounding errors.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
DEFAULT_CURRENCY = "INR"
CURRENCY_SYMBOL = "₹"
INDIAN_DATE_FORMAT = "%d/%m/%Y"
INDIAN_DATETIME_FORMAT = "%d/%m/%Y %H:%M:%S IST"

_PAISE_PER_RUPEE = 100
_TWO_PLACES = Decimal("0.01")


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def ensure_utc(dt: datetime) -> datetime:
    """Normalize a timezone-aware datetime to UTC.

    Raises:
        TypeError: If ``dt`` is not a ``datetime`` instance.
        ValueError: If ``dt`` is naive (missing timezone info).
    """
    if not isinstance(dt, datetime):
        raise TypeError(f"Expected datetime, got {type(dt).__name__}.")
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Naive datetimes are not allowed; provide a timezone-aware datetime.")
    return dt.astimezone(UTC)


def to_ist(dt: datetime) -> datetime:
    """Convert a timezone-aware datetime to Asia/Kolkata (IST)."""
    return ensure_utc(dt).astimezone(IST)


def format_date_ist(dt: datetime) -> str:
    """Format a timezone-aware datetime as DD/MM/YYYY in IST."""
    return to_ist(dt).strftime(INDIAN_DATE_FORMAT)


def format_datetime_ist(dt: datetime) -> str:
    """Format a timezone-aware datetime as DD/MM/YYYY HH:MM:SS IST."""
    return to_ist(dt).strftime(INDIAN_DATETIME_FORMAT)


def format_optional_datetime_ist(dt: datetime | None) -> str | None:
    """Format an optional timezone-aware datetime in IST, preserving ``None``."""
    return format_datetime_ist(dt) if dt is not None else None


def _to_exact_decimal(value: Decimal | int | str) -> Decimal:
    """Convert an exact numeric input to ``Decimal``, rejecting floats and bools."""
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError(
            f"Floating-point and boolean values are forbidden for monetary calculations "
            f"(got {type(value).__name__})."
        )
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("Numeric string cannot be empty.")
        try:
            result = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid decimal value: {value!r}.") from exc
    else:
        raise TypeError(f"Unsupported numeric type: {type(value).__name__}.")

    if not result.is_finite():
        raise ValueError(f"Non-finite decimal value is not allowed: {result!r}.")
    return result


def to_minor_units(amount: Decimal | int | str, *, allow_negative: bool = False) -> int:
    """Convert an INR rupee amount to exact integer paise (minor units).

    Refuses inputs with more than 2 fractional decimal places instead of
    silently rounding or truncating.
    """
    dec = _to_exact_decimal(amount)
    if not allow_negative and dec < 0:
        raise ValueError(f"Monetary amount cannot be negative: {amount!r}.")

    scaled = dec * _PAISE_PER_RUPEE
    if scaled != scaled.to_integral_value():
        raise ValueError(
            f"Amount {amount!r} has sub-paise precision (more than 2 decimal places)."
        )
    return int(scaled)


def from_minor_units(amount_minor: int) -> Decimal:
    """Convert exact integer paise (minor units) to an INR ``Decimal`` with 2 decimals."""
    if isinstance(amount_minor, bool) or not isinstance(amount_minor, int):
        raise TypeError(
            f"amount_minor must be an int (not {type(amount_minor).__name__})."
        )
    return (Decimal(amount_minor) / _PAISE_PER_RUPEE).quantize(_TWO_PLACES)


def _group_indian_integer_digits(digits: str) -> str:
    """Apply Indian numbering system grouping (3, then groups of 2 from the right)."""
    if len(digits) <= 3:
        return digits
    last_three = digits[-3:]
    remaining = digits[:-3]
    groups: list[str] = []
    while len(remaining) > 2:
        groups.append(remaining[-2:])
        remaining = remaining[:-2]
    if remaining:
        groups.append(remaining)
    groups.reverse()
    return ",".join(groups) + "," + last_three


def format_indian_number(value: int | Decimal | str, *, decimals: int | None = None) -> str:
    """Format an exact number using Indian lakh/crore comma grouping.

    Examples:
        >>> format_indian_number(100000)
        '1,00,000'
        >>> format_indian_number(Decimal('12345678.90'), decimals=2)
        '1,23,45,678.90'
    """
    dec = _to_exact_decimal(value)
    if decimals is not None:
        if isinstance(decimals, bool) or not isinstance(decimals, int) or decimals < 0:
            raise ValueError("decimals must be a non-negative integer.")
        quantizer = Decimal(1) if decimals == 0 else Decimal(10) ** -decimals
        if dec != dec.quantize(quantizer):
            # Refuse implicit rounding of extra fractional precision.
            raise ValueError(
                f"Value {value!r} has more precision than requested decimals={decimals}."
            )
        text = f"{dec.quantize(quantizer):f}"
    else:
        text = format(dec, "f")

    sign = ""
    if text.startswith("-"):
        sign = "-"
        text = text[1:]

    if "." in text:
        integer_part, fractional_part = text.split(".", 1)
        return f"{sign}{_group_indian_integer_digits(integer_part)}.{fractional_part}"
    return f"{sign}{_group_indian_integer_digits(text)}"


def format_inr(
    amount_minor: int,
    *,
    include_paise: bool = True,
    use_symbol: bool = True,
) -> str:
    """Format integer paise as an Indian Rupee string using lakh/crore grouping.

    Examples:
        >>> format_inr(123456789)
        '₹12,34,567.89'
        >>> format_inr(10000000, include_paise=False)
        '₹1,00,000'
    """
    amount = from_minor_units(amount_minor)
    is_negative = amount < 0
    abs_amount = -amount if is_negative else amount

    if include_paise:
        formatted = format_indian_number(abs_amount, decimals=2)
    else:
        if amount_minor % _PAISE_PER_RUPEE != 0:
            raise ValueError(
                f"Cannot omit paise for non-whole rupee amount_minor={amount_minor}."
            )
        formatted = format_indian_number(abs_amount, decimals=0)

    prefix = CURRENCY_SYMBOL if use_symbol else f"{DEFAULT_CURRENCY} "
    sign = "-" if is_negative else ""
    return f"{sign}{prefix}{formatted}"


def format_inr_amount(
    amount: Decimal | int | str,
    *,
    include_paise: bool = True,
    use_symbol: bool = True,
) -> str:
    """Format a rupee ``Decimal``, ``int``, or numeric ``str`` as INR."""
    return format_inr(
        to_minor_units(amount, allow_negative=True),
        include_paise=include_paise,
        use_symbol=use_symbol,
    )


def format_currency_minor(amount_minor: int, currency: str) -> str:
    """Format minor units using INR lakh/crore grouping or standard ISO currency display."""
    if currency == DEFAULT_CURRENCY:
        return format_inr(amount_minor)
    return f"{currency} {from_minor_units(amount_minor)}"
