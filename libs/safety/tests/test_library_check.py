"""Slice 9 checks on answers and checklist items that cite regulation. All of it is invented."""

from datetime import date, datetime
from typing import Any

import pytest
from guidance_domain import (
    Answer,
    AnswerClaim,
    Basis,
    ChecklistItem,
    Citation,
    ItemCategory,
    Outcome,
    Passage,
    SourceType,
    Support,
)
from guidance_safety import (
    LIBRARY_VIOLATION_CODES,
    check_library_answer,
    check_library_items,
    figures_not_in_quote,
)

TODAY = date(2026, 12, 26)
AS_OF = date(2025, 3, 3)
CHANGED = "This is the version in force on 3 March 2025. It has changed since."
QUOTE = "An insurer is to answer a grievance within fourteen (14) days."


@pytest.mark.parametrize(
    ("claim", "quote"),
    [
        ("The circular says an insurer is to answer within 14 days.", QUOTE),
        ("Answer within fourteen days.", QUOTE),
        ("A 14-day period.", QUOTE),
        ("No figures here; one of the routes is described.", QUOTE),
        ("Interest of 2% over the bank rate.", "interest at two per cent above the bank rate"),
        ("Up to Rs. 500000.", "not above 5,00,000 rupees"),
        ("Up to ₹5 lakh.", "not above Rs 500000"),
        ("Within twenty one days.", "within 21 days"),
        ("Within 15 working days.", "within fifteen working days"),
        ("Within one month.", "within a month of receipt"),
    ],
)
def test_figures_found_in_quote(claim: str, quote: str) -> None:
    assert figures_not_in_quote(claim, quote) == 0


@pytest.mark.parametrize(
    ("claim", "quote"),
    [
        ("Answer within 30 days.", QUOTE),
        ("Answer within 14 months.", QUOTE),
        ("Answer within 14 working days.", QUOTE),
        ("Answer within 14 days.", "within 14 working days"),
        ("Answer within the fifteenth day.", QUOTE),
        ("Answer within a week.", QUOTE),
        ("Answer within a fortnight.", QUOTE),
        ("Interest is twice the bank rate.", QUOTE),
        ("Interest of 14%.", QUOTE),
        ("Up to Rs 14.", QUOTE),
        ("Up to 5 lakh.", "not above 5 rupees"),
        ("Answer within 14 days, or 7 days if urgent.", QUOTE),
        ("Answer within १५ days.", QUOTE),
    ],
)
def test_figures_missing_from_quote(claim: str, quote: str) -> None:
    assert figures_not_in_quote(claim, quote) > 0


def _passage(**over: Any) -> Passage:
    base: dict[str, Any] = {
        "id": "fia.v1.4.0",
        "source_id": "fia",
        "title": "Fictional Grievance Rules",
        "text": QUOTE,
        "version": "v1",
        "source_type": SourceType.regulation,
    }
    return Passage(**(base | over))


def _cite(**over: Any) -> Citation:
    base: dict[str, Any] = {
        "id": "c1",
        "source_type": SourceType.regulation,
        "passage_id": "fia.v1.4.0",
        "version": "v1",
        "page": 3,
        "clause_ref": "4",
        "reference_no": "FIA/CIR/1/2024",
        "effective_from": date(2024, 4, 1),
        "quote": QUOTE,
    }
    return Citation(**(base | over))


def _answer(
    *cites: Citation,
    text: str = "An insurer is to answer in 14 days.",
    basis: Basis = Basis.regulation_says,
) -> Answer:
    return Answer(
        answer_id="a",
        question_id="q",
        outcome=Outcome.cannot_determine,
        support=Support.partly_supported,
        claims=[AnswerClaim(text=text, basis=basis, citation_ids=[c.id for c in cites])],
        citations=list(cites),
        generated_at=datetime(2026, 12, 26),
    )


def _codes(answer: Answer, passages: list[Passage] | None = None, **kw: Any) -> list[str]:
    kw = {"today": TODAY, "as_of": AS_OF} | kw
    return [v.code for v in check_library_answer(answer, passages or [_passage()], **kw)]


def test_complete_answer_passes() -> None:
    assert _codes(_answer(_cite())) == []


def test_figure_not_in_quote_names_the_claim_not_the_text() -> None:
    out = check_library_answer(
        _answer(_cite(), text="An insurer is to answer in 30 days."),
        [_passage()],
        today=TODAY,
        as_of=AS_OF,
    )
    assert [v.code for v in out] == ["figure_not_in_quote"]
    assert out[0].claim_index == 0 and "30" not in out[0].detail


def test_figure_checked_even_when_basis_is_mislabelled() -> None:
    answer = _answer(_cite(), text="Answer in 30 days.")
    claim = answer.claims[0].model_copy(update={"basis": Basis.general_information})
    assert "figure_not_in_quote" in _codes(answer.model_copy(update={"claims": [claim]}))


@pytest.mark.parametrize("field", ["version", "effective_from", "clause_ref", "page"])
def test_incomplete_citation(field: str) -> None:
    assert "regulation_citation_incomplete" in _codes(_answer(_cite(**{field: None})))


@pytest.mark.parametrize(
    ("over", "as_of"),
    [
        ({"effective_to": AS_OF}, AS_OF),
        ({"effective_from": date(2025, 4, 1)}, AS_OF),
        ({}, None),
    ],
)
def test_version_not_in_force(over: dict[str, Any], as_of: date | None) -> None:
    codes = _codes(_answer(_cite(**over)), as_of=as_of, change_note=CHANGED)
    assert "version_not_in_force" in codes


def test_changed_version_must_be_said() -> None:
    answer = _answer(_cite(effective_to=date(2025, 6, 1)))
    assert _codes(answer) == ["version_change_not_stated"]
    assert _codes(answer, change_note=CHANGED) == ["version_change_not_stated"]
    assert _codes(answer, change_note=CHANGED, notices=[CHANGED]) == []


def test_withdrawn_and_amendment_pending() -> None:
    answer = _answer(_cite())
    assert _codes(answer, withdrawn_version_ids={"v1"}) == ["withdrawn_source_cited"]
    assert _codes(answer, amendment_pending_ids={"fia.v1.4.0"}) == ["amendment_pending_cited"]


def test_two_versions_of_one_document() -> None:
    second = _passage(id="fia.v2.4.0", version="v2")
    answer = _answer(_cite(), _cite(id="c2", passage_id=second.id, version="v2"))
    assert "mixed_versions" in _codes(answer, [_passage(), second])


def test_answer_without_regulation_is_left_alone() -> None:
    cite = _cite(source_type=SourceType.public_info, effective_from=None)
    answer = _answer(cite, basis=Basis.general_information)
    assert _codes(answer, [_passage(source_type=SourceType.public_info)], as_of=None) == []


NOTE = "Reference: FIA/CIR/1/2024. In force from 1 April 2024."


def _item(cite: Citation, **over: Any) -> ChecklistItem:
    base: dict[str, Any] = {
        "item_code": "regulation_grievance_insurer",
        "category": ItemCategory.escalation,
        "found": True,
        "label_code": "grievance_insurer",
        "basis": Basis.regulation_says,
        "citation": cite,
    }
    return ChecklistItem(**(base | over))


def _item_codes(item: ChecklistItem, shown: str | None = NOTE, **kw: Any) -> list[str]:
    strings = {} if shown is None else {item.item_code: [shown]}
    return [v.code for v in check_library_items([item], strings, **kw)]


def test_item_with_label_passes() -> None:
    assert _item_codes(_item(_cite()), today=TODAY) == []


@pytest.mark.parametrize(
    "shown", [None, "In force from 1 April 2024.", "Reference: FIA/CIR/1/2024."]
)
def test_item_without_version_label(shown: str | None) -> None:
    assert _item_codes(_item(_cite()), shown, today=TODAY) == ["missing_version_label"]


def test_item_must_compute_nothing() -> None:
    item = _item(_cite(), rule={"amount": 14, "unit": "days"})
    assert _item_codes(item, today=TODAY) == ["computed_from_regulation"]


def test_item_changed_and_withdrawn_must_be_said() -> None:
    item = _item(_cite(effective_to=date(2025, 6, 1)))
    assert _item_codes(item, today=TODAY) == ["version_change_not_stated"]
    assert _item_codes(item, f"{NOTE} {CHANGED}", today=TODAY, change_note=CHANGED) == []
    gone = _item(_cite())
    withdrawn: dict[str, Any] = {
        "today": TODAY,
        "withdrawn_version_ids": {"v1"},
        "withdrawn_notice": "This source has been withdrawn.",
    }
    assert _item_codes(gone, **withdrawn) == ["withdrawn_source_cited"]
    assert _item_codes(gone, f"{NOTE} This source has been withdrawn.", **withdrawn) == []


def test_item_amendment_pending_and_mixed_versions() -> None:
    first = _item(_cite())
    assert _item_codes(first, today=TODAY, amendment_pending_ids={"fia.v1.4.0"}) == [
        "amendment_pending_cited"
    ]
    second = _item(
        _cite(passage_id="fia.v2.4.0", version="v2"), item_code="regulation_grievance_external"
    )
    out = check_library_items(
        [first, second],
        {first.item_code: [NOTE], second.item_code: [NOTE]},
        today=TODAY,
        passages=[_passage(), _passage(id="fia.v2.4.0", version="v2")],
    )
    assert [v.code for v in out] == ["mixed_versions"]


def test_codes_are_published() -> None:
    assert len(set(LIBRARY_VIOLATION_CODES)) == len(LIBRARY_VIOLATION_CODES) == 9
