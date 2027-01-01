"""Slice 9 types. All documents and publishers here are invented."""

from datetime import date
from typing import Any

import pytest
from guidance_domain import (
    Basis,
    ChecklistItem,
    Citation,
    ItemCategory,
    Passage,
    SourceType,
    TemporalBasis,
    VersionState,
)
from pydantic import ValidationError

_NEW_FIELDS: dict[str, Any] = {
    "publisher": "Fictional Insurance Authority",
    "reference_no": "FIA/CIR/1/2025",
    "issued_on": date(2025, 1, 10),
    "effective_from": date(2025, 4, 1),
    "effective_to": date(2026, 4, 1),
    "clause_ref": "4.2",
    "source_url": "https://example.test/fia/1",
}


def _cite(**over: Any) -> Citation:
    base: dict[str, Any] = {
        "id": "r1",
        "source_type": SourceType.regulation,
        "passage_id": "doc.v1.4-2.0",
        "version": "v1",
        "quote": "An insurer is to acknowledge a grievance.",
    }
    return Citation(**(base | over))


def _item(**over: Any) -> ChecklistItem:
    base: dict[str, Any] = {
        "item_code": "grievance_route",
        "category": ItemCategory.escalation,
        "found": True,
        "label_code": "escalation.grievance_route",
        "basis": Basis.regulation_says,
        "citation": _cite(),
    }
    return ChecklistItem(**(base | over))


def test_version_states_and_temporal_basis() -> None:
    assert [s.value for s in VersionState] == [
        "draft",
        "processing",
        "in_preparation",
        "submitted",
        "returned",
        "approved",
        "superseded",
        "withdrawn",
    ]
    assert [b.value for b in TemporalBasis] == ["event_date", "current"]


def test_new_fields_are_unknown_by_default() -> None:
    passage = Passage(
        id="s1.a.0", source_id="s1", title="T", text="x", source_type=SourceType.public_info
    )
    for name in _NEW_FIELDS:
        assert getattr(passage, name) is None
        assert getattr(_cite(), name) is None
    assert passage.page is None


def test_new_fields_round_trip() -> None:
    cite = _cite(page=3, **_NEW_FIELDS)
    assert Citation.model_validate_json(cite.model_dump_json()) == cite
    passage = Passage(
        id="doc.v1.4-2.0",
        source_id="doc",
        title="T",
        text="x",
        source_type=SourceType.regulation,
        page=3,
        **_NEW_FIELDS,
    )
    assert Passage.model_validate_json(passage.model_dump_json()) == passage
    assert passage.effective_from == date(2025, 4, 1) and passage.page == 3


def test_regulation_item_valid() -> None:
    item = _item(citation=_cite(page=3, **_NEW_FIELDS))
    assert item.basis is Basis.regulation_says and item.due_date is None
    assert ChecklistItem.model_validate_json(item.model_dump_json()) == item


@pytest.mark.parametrize(
    "over",
    [
        {"citation": None},
        {"citation": _cite(quote="  ")},
        {"citation": _cite(passage_id=None)},
        {"citation": _cite(version=None)},
        {"citation": _cite(source_type=SourceType.public_info)},
        {"due_date": date(2027, 1, 1)},
    ],
)
def test_regulation_item_invalid(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _item(**over)
