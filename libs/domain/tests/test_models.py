from datetime import UTC, datetime
from typing import Any

import pytest
from guidance_domain import (
    Answer,
    AnswerClaim,
    Basis,
    Citation,
    Outcome,
    SourceType,
    Support,
)
from pydantic import ValidationError


def cit(cid: str, st: SourceType) -> Citation:
    return Citation(
        id=cid,
        source_type=st,
        document_id="doc_1",
        version="1",
        page=3,
        bbox=(0.1, 0.2, 0.3, 0.4),
        quote="fake quote",
        passage_id="p1",
    )


def make(**kw: Any) -> Answer:
    base: dict[str, Any] = {
        "answer_id": "ans_1",
        "question_id": "q_1",
        "outcome": Outcome.appears_covered,
        "support": Support.well_supported,
        "claims": [AnswerClaim(text="t", basis=Basis.policy_says, citation_ids=["c1"])],
        "citations": [cit("c1", SourceType.user_policy)],
        "generated_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    base.update(kw)
    return Answer(**base)


def claim(basis: Basis, *ids: str) -> list[AnswerClaim]:
    return [AnswerClaim(text="t", basis=basis, citation_ids=list(ids))]


@pytest.mark.parametrize(
    ("basis", "bad", "good"),
    [
        (Basis.policy_says, SourceType.regulation, SourceType.user_schedule),
        (Basis.regulation_says, SourceType.user_policy, SourceType.regulation),
        (Basis.based_on_documents, SourceType.public_info, SourceType.user_document),
    ],
)
def test_basis_needs_matching_source(basis: Basis, bad: SourceType, good: SourceType) -> None:
    with pytest.raises(ValidationError):
        make(claims=claim(basis, "c1"), citations=[cit("c1", bad)])
    with pytest.raises(ValidationError):
        make(claims=claim(basis))  # no citations at all
    make(claims=claim(basis, "c1"), citations=[cit("c1", good)])


def test_other_bases_need_no_citation() -> None:
    make(claims=claim(Basis.user_stated), citations=[])


def test_unknown_citation_id_rejected() -> None:
    with pytest.raises(ValidationError):
        make(claims=claim(Basis.user_stated, "nope"))


def test_cannot_determine_not_well_supported() -> None:
    with pytest.raises(ValidationError):
        make(outcome=Outcome.cannot_determine, support=Support.well_supported)
    make(outcome=Outcome.cannot_determine, support=Support.cannot_determine)


def test_disclaimer_default_and_never_empty() -> None:
    assert make().disclaimer == "Guidance only. Your insurer decides the claim."
    for bad in ("", "   "):
        with pytest.raises(ValidationError):
            make(disclaimer=bad)


def test_json_round_trip_lossless() -> None:
    a = make(missing=["m"], assumptions=["a"], next_steps=["n"])
    again = Answer.model_validate_json(a.model_dump_json())
    assert again == a
    assert again.model_dump_json() == a.model_dump_json()
    assert '"outcome":"appears_covered"' in a.model_dump_json()
