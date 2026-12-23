"""Tests for India locale timezone, date formatting, and exact INR monetary helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.core.locale import (
    IST,
    format_date_ist,
    format_datetime_ist,
    format_indian_number,
    format_inr,
    format_inr_amount,
    from_minor_units,
    to_ist,
    to_minor_units,
)


def test_ist_conversion_and_date_formatting_handles_midnight_rollover() -> None:
    # 2026-12-23 18:45:00 UTC == 2026-12-24 00:15:00 IST
    utc_dt = datetime(2026, 12, 23, 18, 45, 0, tzinfo=timezone.utc)
    ist_dt = to_ist(utc_dt)

    assert ist_dt.tzinfo == IST
    assert ist_dt.day == 24
    assert format_date_ist(utc_dt) == "24/12/2026"
    assert format_datetime_ist(utc_dt) == "24/12/2026 00:15:00 IST"


def test_timezone_helpers_reject_naive_datetime() -> None:
    naive = datetime(2026, 12, 23, 12, 0, 0)
    with pytest.raises(ValueError, match="Naive datetimes"):
        to_ist(naive)
    with pytest.raises(ValueError, match="Naive datetimes"):
        format_date_ist(naive)


@pytest.mark.parametrize(
    ("raw_amount", "expected_minor"),
    [
        (0, 0),
        (500, 50000),
        ("1234.56", 123456),
        (Decimal("100000.05"), 10000005),
        (Decimal("10.5"), 1050),
    ],
)
def test_to_minor_units_and_roundtrip(raw_amount: Decimal | int | str, expected_minor: int) -> None:
    minor = to_minor_units(raw_amount)
    assert minor == expected_minor
    assert from_minor_units(minor) == Decimal(str(raw_amount)).quantize(Decimal("0.01"))


@pytest.mark.parametrize("bad_value", [12.34, True, False])
def test_monetary_helpers_reject_float_and_bool(bad_value: object) -> None:
    with pytest.raises(TypeError, match="forbidden"):
        to_minor_units(bad_value)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="forbidden"):
        format_indian_number(bad_value)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        from_minor_units(bad_value)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_amount", ["-1.00", "10.123", "NaN", "Infinity", ""])
def test_to_minor_units_rejects_invalid_amounts(bad_amount: str) -> None:
    with pytest.raises(ValueError):
        to_minor_units(bad_amount)


@pytest.mark.parametrize(
    ("value", "decimals", "expected"),
    [
        (0, None, "0"),
        (999, None, "999"),
        (1000, None, "1,000"),
        (12345, None, "12,345"),
        (100000, None, "1,00,000"),
        (1234567, None, "12,34,567"),
        (10000000, None, "1,00,00,000"),
        (123456789, None, "12,34,56,789"),
        (-1234567, None, "-12,34,567"),
        (Decimal("12345678.90"), 2, "1,23,45,678.90"),
    ],
)
def test_format_indian_number_lakh_and_crore(
    value: int | Decimal, decimals: int | None, expected: str
) -> None:
    assert format_indian_number(value, decimals=decimals) == expected


def test_format_inr_variants() -> None:
    assert format_inr(0) == "₹0.00"
    assert format_inr(123456789) == "₹12,34,567.89"
    assert format_inr(1000000000, include_paise=False) == "₹1,00,00,000"
    assert format_inr(10000000, use_symbol=False) == "INR 1,00,000.00"
    assert format_inr(-50025) == "-₹500.25"
    assert format_inr_amount(Decimal("2500000.50")) == "₹25,00,000.50"

    with pytest.raises(ValueError, match="Cannot omit paise"):
        format_inr(10050, include_paise=False)
