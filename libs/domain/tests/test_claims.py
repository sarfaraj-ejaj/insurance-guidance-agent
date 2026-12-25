import re
from datetime import UTC, date, datetime
from typing import Any

import pytest
from guidance_domain import (
    Basis,
    ChecklistItem,
    Citation,
    ClaimCase,
    ClaimType,
    ItemCategory,
    ItemState,
    SourceType,
)
from pydantic import ValidationError


def _policy_cite(quote: str = "Submit within 30 days of discharge.") -> Citation:
    return Citation(
        id="c1", source_type=SourceType.user_policy, document_id="doc_1", page=7, quote=quote
    )


def _general_cite() -> Citation:
    return Citation(
        id="k1",
        source_type=SourceType.public_info,
        passage_id="kb1.a.0",
        version="2026-01",
        quote="Hospitals often ask for a discharge summary.",
    )


def _item(**over: Any) -> ChecklistItem:
    base: dict[str, Any] = {
        "item_code": "submission_window",
        "category": ItemCategory.deadline,
        "found": True,
        "label_code": "deadline.submission_window",
        "basis": Basis.policy_says,
        "citation": _policy_cite(),
    }
    base.update(over)
    return ChecklistItem(**base)


def test_enums() -> None:
    assert {c.value for c in ClaimType} == {"cashless", "reimbursement", "pre_authorisation"}
    assert {c.value for c in ItemCategory} == {
        "deadline",
        "document",
        "step",
        "escalation",
        "general",
    }
    assert {s.value for s in ItemState} == {"todo", "done", "not_applicable"}


def test_valid_policy_item_defaults_and_frozen() -> None:
    item = _item(rule={"amount": 30, "unit": "days"}, due_date=date(2027, 1, 20))
    assert item.state is ItemState.todo and item.conflict is False
    with pytest.raises(ValidationError):
        item.state = ItemState.done  # type: ignore[misc]


def test_valid_general_item() -> None:
    item = _item(
        item_code="doc_discharge",
        category=ItemCategory.general,
        basis=Basis.general_information,
        citation=_general_cite(),
    )
    assert item.citation is not None and item.citation.passage_id == "kb1.a.0"


def test_valid_not_found_item() -> None:
    item = _item(found=False, basis=None, citation=None)
    assert item.rule is None and item.due_date is None and item.conflict is False


@pytest.mark.parametrize(
    "over",
    [
        {"found": True, "basis": None, "citation": None},  # found without basis
        {"found": False},  # basis without found (citation also present)
        {"citation": None},  # policy_says without citation
        {"citation": _policy_cite(quote="  ")},  # empty quote
        {"basis": Basis.general_information, "citation": None},
        {"basis": Basis.general_information, "citation": _policy_cite()},  # no passage/version
        {
            "basis": Basis.general_information,
            "citation": Citation(
                id="k", source_type=SourceType.public_info, passage_id="p", quote="q"
            ),
        },  # no version
        {
            "basis": Basis.general_information,
            "citation": _general_cite(),
            "due_date": date(2027, 1, 1),
        },  # due_date only with policy_says
        {"basis": Basis.user_stated},  # basis outside the two allowed
        {"basis": Basis.regulation_says},
    ],
)
def test_invalid_items(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _item(**over)


@pytest.mark.parametrize(
    "over",
    [
        {"citation": _policy_cite()},
        {"rule": {"amount": 1}},
        {"due_date": date(2027, 1, 1)},
        {"conflict": True},
    ],
)
def test_not_found_item_carries_nothing(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _item(found=False, basis=None, **({"citation": None} | over))


def test_claim_case_round_trip() -> None:
    case = ClaimCase(
        id="clm_1",
        claim_type=ClaimType.reimbursement,
        policy_document_id="doc_1",
        admission_date=None,
        discharge_date=date(2026, 12, 20),
        event_date=None,
        generator_version="g1",
        catalogue_version="c1",
        generated_at=datetime(2026, 12, 16, tzinfo=UTC),
        items=[_item(), _item(item_code="x", found=False, basis=None, citation=None)],
        disclaimer="Guidance only.",
    )
    assert ClaimCase.model_validate_json(case.model_dump_json()) == case
    with pytest.raises(ValidationError):
        case.id = "other"  # type: ignore[misc]


_OUTCOME_WORDS = {
    "approved",
    "approve",
    "approval",
    "payable",
    "paid",
    "settled",
    "eligible",
    "entitled",
    "guaranteed",
    "accepted",
    "rejected",
    "denied",
    # "status" is allowed since Slice 7: ClaimCase.status is the generation state
    # (generating/ready/failed), never an insurer decision.
}


def _strings(node: Any, path: str = "") -> list[tuple[str, str]]:
    """Every key, enum value, title and description in a JSON schema."""
    out: list[tuple[str, str]] = []
    if isinstance(node, dict):
        for k, v in node.items():
            out.append((path, str(k)))
            if k == "properties" and isinstance(v, dict):
                out.extend((path, str(name)) for name in v)
            out.extend(_strings(v, f"{path}/{k}"))
    elif isinstance(node, list):
        for v in node:
            out.extend(_strings(v, path))
    elif isinstance(node, str):
        out.append((path, node))
    return out


def test_no_outcome_vocabulary_in_claim_schemas() -> None:
    offenders: list[tuple[str, str]] = []
    for model in (ChecklistItem, ClaimCase):
        for where, text in _strings(model.model_json_schema()):
            tokens = set(re.split(r"[^a-z]+", text.lower()))
            if tokens & _OUTCOME_WORDS:
                offenders.append((model.__name__ + where, text))
    assert offenders == []


def test_outcome_scan_catches_a_planted_field() -> None:
    from pydantic import create_model

    bad = create_model("Bad", claim_status=(str, ...), approved=(bool, ...))
    hits = [
        t
        for _, t in _strings(bad.model_json_schema())
        if set(re.split(r"[^a-z]+", t)) & _OUTCOME_WORDS
    ]
    assert hits
