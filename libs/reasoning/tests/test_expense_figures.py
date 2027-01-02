from decimal import Decimal

import pytest
from guidance_domain import (
    ExpenseCategory,
    LimitBasis,
    LimitRule,
    PageQuality,
    PolicyTerm,
    TermKind,
    TextSource,
)
from guidance_reasoning.expense_figures import parse_rule

D = Decimal
DAY = LimitBasis.per_day
HOSP = LimitBasis.per_hospitalisation
NOT = LimitRule(basis=LimitBasis.not_computable)


def term(quote: str, kind: TermKind = TermKind.limit, ocr: bool = False) -> PolicyTerm:
    return PolicyTerm(
        kind=kind,
        category=ExpenseCategory.room_rent,
        passage_id="p1",
        quote=quote,
        page=1,
        read_by=TextSource.ocr if ocr else TextSource.text_layer,
        quality=PageQuality.good,
    )


@pytest.mark.parametrize(
    ("quote", "rule"),
    [
        ("Room rent is payable up to ₹5,000 per day.", LimitRule(basis=DAY, flat=D(5000))),
        ("4.2 Room rent up to Rs. 5,000/- per day.", LimitRule(basis=DAY, flat=D(5000))),
        ("Room rent above INR 7,500 a day is not payable.", LimitRule(basis=DAY, flat=D(7500))),
        (
            "Room rent up to 1% of the sum insured per day.",
            LimitRule(basis=DAY, percent_of_sum_insured=D(1)),
        ),
        (
            "ICU up to 2 per cent of sum insured per day.",
            LimitRule(basis=DAY, percent_of_sum_insured=D(2)),
        ),
        (
            "Room rent up to 1% of sum insured or ₹5,000 per day, whichever is lower.",
            LimitRule(basis=DAY, flat=D(5000), percent_of_sum_insured=D(1)),
        ),
        (
            "Ambulance charges up to ₹2,000 per hospitalisation.",
            LimitRule(basis=HOSP, flat=D(2000)),
        ),
        ("Medicines up to Rs 1 lakh per claim.", LimitRule(basis=HOSP, flat=D(100000))),
        ("Ambulance up to ₹2,000 per policy year.", NOT),
        ("A lifetime limit of ₹40,000 applies.", NOT),
        ("Cover is ₹40,000 per eye.", NOT),
        ("Room rent is limited to a single private room.", NOT),
        ("Accommodation on twin sharing basis.", NOT),
    ],
)
def test_caps(quote: str, rule: LimitRule) -> None:
    assert parse_rule(term(quote)) == rule


@pytest.mark.parametrize(
    "quote",
    [
        "A co-payment of 20% applies to every claim.",
        "You bear a copay of 20 per cent on all claims under this policy.",
    ],
)
def test_copay(quote: str) -> None:
    assert parse_rule(term(quote, TermKind.copay)) == LimitRule(percent_copay=D(20))


@pytest.mark.parametrize(
    "quote",
    [
        # conditions
        "Room rent up to ₹5,000 per day in metro cities.",
        "Room rent up to ₹5,000 per day unless an add-on is bought.",
        "Room rent up to ₹5,000 per day except in network hospitals.",
        "Room rent up to ₹5,000 per day if the insured chooses.",
        "Cataract surgery up to ₹40,000 per claim.",
        "A co-payment of 20% applies to persons aged above 60.",
        "A co-payment of 20% applies to claims in Zone A.",
        # not exactly one rule
        "Room rent ₹5,000 per day and ICU ₹10,000 per day.",
        "Room rent up to ₹5,000 per day for 10 days.",
        "Room rent up to 1% of sum insured or ₹5,000 per day, whichever is higher.",
        "Room rent up to 1% of sum insured or ₹5,000 per day.",
        "Room rent up to ₹5,000 per day, whichever is lower.",
        "Room rent up to ₹5,000 per day or ₹50,000 per hospitalisation.",
        "Room rent up to 1% per day.",
        "Room rent up to ₹5,000.",
        "Doctor fees up to ₹500 per visit.",
        "Room rent up to Rupees five thousand per day.",
        "Room rent up to 5,000 per day.",
        "Room rent up to ₹५००० per day.",
        "Room rent up to ₹0 per day.",
        "A co-payment of 20% applies and room rent is capped at ₹5,000 per day.",
        "A co-payment applies.",
        "There is no limit on room rent.",
        "Room rent is paid at actuals.",
    ],
)
def test_no_figure(quote: str) -> None:
    assert parse_rule(term(quote)) is None


def test_scanned_text_gives_no_rule() -> None:
    assert parse_rule(term("Room rent up to ₹5,000 per day.", ocr=True)) is None


@pytest.mark.parametrize("kind", [TermKind.deductible, TermKind.proportionate_deduction])
def test_bill_level_kinds_have_no_rule(kind: TermKind) -> None:
    assert parse_rule(term("A deductible of ₹25,000 per claim applies.", kind)) is None
