from decimal import Decimal

import pytest
from guidance_reasoning import copay_share, parse_inr_amount, remaining_sum_insured

D = Decimal


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("INR 7,50,000", D(750000)), ("Rs. 5 lakh", D(500000)), ("₹ 1.5 crore", D(15000000)),
        ("5,00,000/-", D(500000)), ("500000", D(500000)), ("Rs 5 Lakhs", D(500000)),
        ("rs.2 lacs", D(200000)), ("1,00,00,000", D(10000000)), ("750,000", D(750000)),
        ("₹500000.50", D("500000.50")), ("  INR   10 cr ", D(100000000)), ("0", D(0)),
        ("10,000", D(10000)), ("2.25 lakh", D(225000)),
    ],
)  # fmt: skip
def test_parse_ok(text: str, expected: Decimal) -> None:
    assert parse_inr_amount(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", "unlimited", "5-10 lakh", "50%", "-5", "1,2,3", "12,34,56,7", "5 lakh crore", "Rs.",
     "5 million", "USD 500", "1e5", "5,00,000/- or more", "NaN", "Infinity", "٥٠٠", "5 lakhh",
     "1,00", "1.", ".5", "9" * 60, "5 lakh 3 thousand", "₹₹5"],
)  # fmt: skip
def test_parse_rejects(text: str) -> None:
    assert parse_inr_amount(text) is None


def test_parse_non_string() -> None:
    assert parse_inr_amount(None) is None  # type: ignore[arg-type]


def test_remaining() -> None:
    assert remaining_sum_insured(D(500000), D(120000)) == D(380000)
    assert remaining_sum_insured(D(500000), D(500000)) == D(0)
    assert remaining_sum_insured(D(500000), D(900000)) == D(0)
    assert remaining_sum_insured(None, D(1)) is None
    assert remaining_sum_insured(D(1), None) is None
    assert remaining_sum_insured(D(-1), D(0)) is None
    assert remaining_sum_insured(D("NaN"), D(0)) is None
    assert remaining_sum_insured(D("Infinity"), D(0)) is None


def test_copay() -> None:
    assert copay_share(D(100000), D(20)) == (D("80000.00"), D("20000.00"))
    assert copay_share(D(0), D(20)) == (D("0.00"), D("0.00"))
    assert copay_share(D(100), D(0)) == (D("100.00"), D("0.00"))
    assert copay_share(D(100), D(100)) == (D("0.00"), D("100.00"))
    assert copay_share(None, D(10)) is None
    assert copay_share(D(10), None) is None
    assert copay_share(D(10), D(101)) is None
    assert copay_share(D(10), D(-1)) is None
    assert copay_share(D(-10), D(10)) is None


def test_copay_sums_and_rounding_property() -> None:
    for amount in (D("0.01"), D("1"), D("33.33"), D("999.99"), D("123456.789"), D("1000000")):
        for pct in (D(0), D("0.5"), D(5), D("7.5"), D(10), D("12.5"), D(20), D("33.33"), D(100)):
            res = copay_share(amount, pct)
            assert res is not None
            insurer, user = res
            assert insurer + user == amount.quantize(D("0.01"), rounding="ROUND_HALF_UP")
            assert insurer >= 0 and user >= 0
            assert insurer.as_tuple().exponent == -2 and user.as_tuple().exponent == -2
