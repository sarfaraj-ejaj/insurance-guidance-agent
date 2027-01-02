"""Slice 10 types. All documents and amounts here are invented."""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from guidance_domain import (
    BillNote,
    BillNoteCode,
    CategoryLimit,
    Citation,
    ExpenseAssessment,
    ExpenseCategory,
    ExpenseLine,
    ExpenseReason,
    ExpenseRequest,
    LimitBasis,
    LimitRule,
    LineResult,
    Outcome,
    PageQuality,
    PolicyTerm,
    SourceType,
    TermKind,
    TextSource,
)
from pydantic import ValidationError

_LIMITED = Outcome.appears_covered_with_limits


def _line(**over: Any) -> ExpenseLine:
    base: dict[str, Any] = {"category": "room_rent", "amount": "24000.00", "days": 3}
    return ExpenseLine(**(base | over))


def _term(**over: Any) -> PolicyTerm:
    base: dict[str, Any] = {
        "kind": TermKind.limit,
        "category": ExpenseCategory.room_rent,
        "passage_id": "doc_x.1.0",
        "quote": "Room rent up to 1% of the sum insured per day.",
        "page": 2,
        "read_by": TextSource.text_layer,
        "quality": PageQuality.good,
    }
    return PolicyTerm(**(base | over))


def _result(**over: Any) -> LineResult:
    base: dict[str, Any] = {
        "index": 0,
        "category": "room_rent",
        "amount": "24000.00",
        "days": 3,
        "outcome": _LIMITED,
    }
    return LineResult(**(base | over))


def _cite(cid: str = "c1") -> Citation:
    return Citation(id=cid, source_type=SourceType.user_policy, quote="Invented clause.")


def test_closed_lists() -> None:
    assert [c.value for c in ExpenseCategory] == [
        "room_rent",
        "icu",
        "nursing",
        "doctor_fees",
        "surgery_and_theatre",
        "medicines",
        "consumables",
        "diagnostics",
        "implants_and_devices",
        "ambulance",
        "admin_charges",
        "other",
    ]
    assert [k.value for k in TermKind] == [
        "cover",
        "exclusion",
        "limit",
        "copay",
        "deductible",
        "proportionate_deduction",
    ]
    assert [b.value for b in LimitBasis] == ["per_day", "per_hospitalisation", "not_computable"]
    assert [r.value for r in ExpenseReason] == [
        "other_category",
        "no_clause",
        "conflicting_clauses",
        "unaccounted_clause",
        "unreadable_pages",
        "poor_scan",
        "conflicting_figures",
        "conditions",
        "period_limit",
        "room_type",
        "scanned_text",
        "sum_insured_unknown",
        "figure_not_read",
        "no_limit_stated",
        "copay_omitted_deductible",
        "proportionate_deduction_possible",
    ]
    assert [c.value for c in BillNoteCode] == [
        "copay",
        "deductible",
        "sum_insured_exceeded",
        "proportionate_deduction",
        "unreadable_pages",
        "scanned_document",
    ]


@pytest.mark.parametrize(
    "over",
    [
        {},
        {"amount": "100000000"},
        {"amount": "0.01"},
        {"category": "icu", "days": 365},
        {"category": "medicines", "days": None},
        {"category": "other", "days": None},
    ],
)
def test_line_valid(over: dict[str, Any]) -> None:
    assert _line(**over).amount > 0


@pytest.mark.parametrize(
    "over",
    [
        {"amount": "0"},
        {"amount": "-1"},
        {"amount": "1.001"},
        {"amount": "100000000.01"},
        {"amount": "NaN"},
        {"amount": "Infinity"},
        {"days": None},
        {"days": 0},
        {"days": 366},
        {"category": "icu", "days": None},
        {"category": "medicines"},  # days not accepted
        {"category": "physiotherapy", "days": None},
        {"description": "free text"},
    ],
)
def test_line_invalid(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _line(**over)


def test_amounts_are_decimal_strings_in_json() -> None:
    assert _line().model_dump(mode="json")["amount"] == "24000.00"
    assert _line().amount == Decimal("24000.00")


def test_request() -> None:
    request = ExpenseRequest(policy_document_id="doc_x", lines=[_line()])
    assert request.supporting_document_ids == [] and request.admission_date is None
    full = ExpenseRequest(
        policy_document_id="doc_x",
        supporting_document_ids=["a", "b", "c"],
        admission_date=date(2026, 11, 2),
        lines=[_line()] * 30,  # several lines may share a category
    )
    assert ExpenseRequest.model_validate_json(full.model_dump_json()) == full


@pytest.mark.parametrize(
    "over",
    [
        {"policy_document_id": ""},
        {"supporting_document_ids": ["a", "b", "c", "d"]},
        {"supporting_document_ids": [""]},
        {"lines": []},
        {"lines": [_line()] * 31},
        {"sum_insured": "500000"},  # the user does not type it
    ],
)
def test_request_invalid(over: dict[str, Any]) -> None:
    base: dict[str, Any] = {"policy_document_id": "doc_x", "lines": [_line()]}
    with pytest.raises(ValidationError):
        ExpenseRequest(**(base | over))


def test_policy_term() -> None:
    assert _term(category=None, page=None).category is None  # None = all categories
    assert _term().citation_id == _term(kind=TermKind.cover).citation_id
    assert _term().citation_id.startswith("doc_x.1.0#")
    assert _term().citation_id != _term(quote="Another clause.").citation_id
    for over in ({"quote": "  "}, {"passage_id": ""}):
        with pytest.raises(ValidationError):
            _term(**over)


@pytest.mark.parametrize("name", ["kind", "category", "page", "read_by", "quality"])
def test_policy_term_has_no_silent_defaults(name: str) -> None:
    data = _term().model_dump()
    del data[name]
    with pytest.raises(ValidationError):
        PolicyTerm(**data)


@pytest.mark.parametrize(
    "rule",
    [
        {"basis": "per_day", "flat": "5000"},
        {"basis": "per_day", "percent_of_sum_insured": "1"},
        {"basis": "per_day", "flat": "5000", "percent_of_sum_insured": "1"},  # lower of two
        {"basis": "per_hospitalisation", "flat": "40000"},
        {"basis": "not_computable"},
        {"percent_copay": "20"},
    ],
)
def test_limit_rule_valid(rule: dict[str, Any]) -> None:
    assert LimitRule(**rule)


@pytest.mark.parametrize(
    "rule",
    [
        {},
        {"flat": "5000"},
        {"basis": "per_day"},
        {"basis": "not_computable", "flat": "5000"},
        {"basis": "per_day", "flat": "5000", "percent_copay": "20"},
        {"basis": "per_day", "flat": "0"},
        {"basis": "per_day", "percent_of_sum_insured": "101"},
        {"percent_copay": "0"},
    ],
)
def test_limit_rule_invalid(rule: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        LimitRule(**rule)


def test_line_result_unknown_by_default() -> None:
    result = _result(outcome=Outcome.cannot_determine)
    for name in ("limit_amount", "above_limit", "copay_percent", "copay_amount"):
        assert getattr(result, name) is None
    assert result.reason_codes == [] and result.texts == [] and result.citation_ids == []


def test_line_result_figures() -> None:
    result = _result(limit_amount="15000.00", above_limit="9000.00")
    assert LineResult.model_validate_json(result.model_dump_json()) == result
    assert _result(copay_percent="20").copay_amount is None
    assert _result(copay_percent="20", copay_amount="3000.00").copay_amount == Decimal("3000")


@pytest.mark.parametrize(
    "over",
    [
        {"limit_amount": "15000.00"},
        {"above_limit": "9000.00"},
        {"limit_amount": "15000.001", "above_limit": "0"},
        {"limit_amount": "15000", "above_limit": "-1"},
        {"copay_amount": "10.00"},
        {"outcome": Outcome.appears_covered, "limit_amount": "1", "above_limit": "0"},
        {"outcome": Outcome.cannot_determine, "copay_percent": "20"},
        {"outcome": Outcome.appears_not_covered, "limit_amount": "1", "above_limit": "0"},
        {"category": "other", "days": None},
        {"index": -1},
    ],
)
def test_line_result_invalid(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _result(**over)


def _assessment(**over: Any) -> ExpenseAssessment:
    base: dict[str, Any] = {"lines": [_result(citation_ids=["c1"])], "citations": [_cite()]}
    return ExpenseAssessment(**(base | over))


def test_assessment() -> None:
    bare = _assessment()
    assert bare.category_limits == [] and bare.bill_notes == [] and bare.notices == []
    assert bare.disclaimer == ""  # render_expense fills it; safety rejects it if still empty
    full = _assessment(
        category_limits=[
            CategoryLimit(
                category=ExpenseCategory.ambulance,
                total=Decimal("3000"),
                limit_amount=Decimal("2000"),
                above_limit=Decimal("1000"),
                citation_ids=["c1"],
            )
        ],
        bill_notes=[BillNote(code=BillNoteCode.deductible, citation_ids=["c1"])],
    )
    assert full.bill_notes[0].text == ""
    assert ExpenseAssessment.model_validate_json(full.model_dump_json()) == full


@pytest.mark.parametrize(
    "over",
    [
        {"lines": []},
        {"citations": []},
        {"citations": [_cite(), _cite()]},
        {"bill_notes": [BillNote(code=BillNoteCode.copay, citation_ids=["zz"])]},
        {
            "category_limits": [
                CategoryLimit(
                    category=ExpenseCategory.ambulance,
                    total=Decimal("1"),
                    limit_amount=Decimal("1"),
                    above_limit=Decimal("0"),
                    citation_ids=["zz"],
                )
            ]
        },
        {"lines": [_result(index=1)]},
    ],
)
def test_assessment_invalid(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _assessment(**over)
