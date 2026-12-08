from __future__ import annotations

import pytest

from firm_payments.payments import parse_amount_to_cents


@pytest.mark.parametrize(
    ("amount", "expected_cents"),
    [
        ("1", 100),
        ("1.2", 120),
        ("1.20", 120),
        ("0001.20", 120),
        ("00000000000000000001", 100),
        ("0.01", 1),
        ("92233720368547758.07", 9_223_372_036_854_775_807),
    ],
)
def test_amount_strings_convert_to_exact_cents(amount: str, expected_cents: int) -> None:
    assert parse_amount_to_cents(amount) == expected_cents


@pytest.mark.parametrize(
    "amount",
    [
        "0",
        "0.00",
        "-1",
        "+1",
        "1.001",
        "1e2",
        "$1",
        " 1",
        "92233720368547758.08",
    ],
)
def test_invalid_or_out_of_range_amounts_are_rejected(amount: str) -> None:
    with pytest.raises(ValueError):
        parse_amount_to_cents(amount)


def test_amount_text_has_a_bounded_length() -> None:
    with pytest.raises(ValueError):
        parse_amount_to_cents("0" * 10000 + "1")
