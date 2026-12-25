from datetime import UTC, datetime

import pytest
from guidance_domain import ClaimCase, ClaimProgress, ClaimStatus, ClaimType, Stage
from pydantic import ValidationError


def _case(**extra: object) -> ClaimCase:
    return ClaimCase(
        id="c1",
        claim_type=ClaimType.cashless,
        policy_document_id="doc_1",
        generator_version="g1",
        catalogue_version="k1",
        generated_at=datetime(2026, 1, 1, tzinfo=UTC),
        items=[],
        disclaimer="d",
        **extra,  # type: ignore[arg-type]
    )


def test_stage_values() -> None:
    assert [s.value for s in Stage] == [
        "classifying",
        "retrieving",
        "analysing",
        "verifying",
        "composing",
    ]


def test_status_values() -> None:
    assert {s.value for s in ClaimStatus} == {"generating", "ready", "failed"}


def test_progress_bounds() -> None:
    assert ClaimProgress(done=0, total=0).total == 0
    assert ClaimProgress(done=2, total=5).done == 2
    for done, total in [(-1, 3), (4, 3)]:
        with pytest.raises(ValidationError):
            ClaimProgress(done=done, total=total)


def test_progress_frozen() -> None:
    p = ClaimProgress(done=1, total=2)
    with pytest.raises(ValidationError):
        p.done = 2


def test_claim_case_defaults_and_status() -> None:
    case = _case()
    assert case.status is ClaimStatus.ready
    assert case.progress is None
    gen = _case(status=ClaimStatus.generating, progress=ClaimProgress(done=1, total=4))
    assert gen.status is ClaimStatus.generating
    assert gen.progress == ClaimProgress(done=1, total=4)
