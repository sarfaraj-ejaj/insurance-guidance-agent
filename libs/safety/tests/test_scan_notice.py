"""Slice 6, S13: anything resting on scanned text must carry the scan notice."""

from datetime import UTC, datetime

import pytest
from guidance_domain import (
    Answer,
    AnswerClaim,
    Basis,
    Citation,
    Outcome,
    Passage,
    SourceType,
    Support,
    TextSource,
)
from guidance_safety import (
    CLAIM_VIOLATION_CODES,
    COVERAGE_VIOLATION_CODES,
    ClaimTextItem,
    check_claim_plan,
    check_coverage_answer,
)

NOTICE = "Some of this is our reading of your scan. Check it against your page."
QUOTE = "Cataract surgery is covered"


def passage(text_source: TextSource = TextSource.text_layer) -> Passage:
    return Passage(
        id="p1",
        source_id="s",
        title="Policy",
        text=QUOTE,
        source_type=SourceType.user_policy,
        text_source=text_source,
    )


def answer(
    read_by: TextSource = TextSource.text_layer,
    *,
    cited: bool = True,
    disclaimer: str = "Guidance only.",
    next_steps: list[str] | None = None,
    assumptions: list[str] | None = None,
) -> Answer:
    cite = Citation(
        id="c1",
        source_type=SourceType.user_policy,
        quote=QUOTE,
        passage_id="p1",
        read_by=read_by,
    )
    return Answer.model_construct(
        answer_id="a",
        question_id="q",
        outcome=Outcome.appears_covered,
        support=Support.partly_supported,
        claims=[
            AnswerClaim(text="It may be covered.", basis=Basis.policy_says, citation_ids=["c1"])
        ],
        citations=[cite] if cited else [],
        missing=[],
        assumptions=assumptions or [],
        next_steps=next_steps or [],
        disclaimer=disclaimer,
        generated_at=datetime.now(UTC),
    )


def codes(a: Answer, p: Passage | None = None, **kw: object) -> list[str]:
    return [v.code for v in check_coverage_answer(a, [p or passage()], **kw)]  # type: ignore[arg-type]


def test_codes_listed() -> None:
    assert "missing_scan_notice" in COVERAGE_VIOLATION_CODES
    assert "missing_scan_notice" in CLAIM_VIOLATION_CODES


def test_text_layer_answer_needs_no_notice() -> None:
    assert codes(answer()) == []
    assert codes(answer(), scan_notice=NOTICE) == []


def test_ocr_citation_without_notice_flagged() -> None:
    assert codes(answer(TextSource.ocr), scan_notice=NOTICE) == ["missing_scan_notice"]


def test_ocr_passage_counts_even_if_citation_not_marked() -> None:
    got = codes(answer(), passage(TextSource.ocr), scan_notice=NOTICE)
    assert got == ["missing_scan_notice"]


def test_uncited_ocr_passage_does_not_count() -> None:
    other = passage(TextSource.ocr).model_copy(update={"id": "p2"})
    got = check_coverage_answer(answer(), [passage(), other], scan_notice=NOTICE)
    assert got == []


@pytest.mark.parametrize("expected", [None, "", "  "])
def test_fails_closed_without_expected_text(expected: str | None) -> None:
    a = answer(TextSource.ocr)
    assert codes(a, scan_notice=expected) == ["missing_scan_notice"]


@pytest.mark.parametrize(
    "kw",
    [
        {"disclaimer": f"Guidance only. {NOTICE}"},
        {"next_steps": [NOTICE]},
        {"assumptions": [NOTICE.upper().replace(" ", "  ")]},
    ],
)
def test_notice_anywhere_in_the_answer_satisfies(kw: dict[str, object]) -> None:
    assert codes(answer(TextSource.ocr, **kw), scan_notice=NOTICE) == []  # type: ignore[arg-type]


def test_notice_beside_the_answer_satisfies() -> None:
    assert codes(answer(TextSource.ocr), scan_notice=NOTICE, notices=[NOTICE]) == []


def test_partial_notice_does_not_satisfy() -> None:
    a = answer(TextSource.ocr, next_steps=["This is our reading of your scan."])
    assert codes(a, scan_notice=NOTICE) == ["missing_scan_notice"]


ITEMS = [ClaimTextItem("a", "Documents your policy asks for", quotes=("Submit the bills.",))]


def claim_codes(**kw: object) -> list[str]:
    return [v.code for v in check_claim_plan(ITEMS, **kw)]  # type: ignore[arg-type]


def test_claim_plan_from_text_layer_unchanged() -> None:
    assert claim_codes() == []
    assert claim_codes(scan_notice=NOTICE) == []


def test_claim_plan_from_scan_needs_notice() -> None:
    assert claim_codes(read_by_ocr=True) == ["missing_scan_notice"]
    assert claim_codes(read_by_ocr=True, scan_notice=NOTICE) == ["missing_scan_notice"]
    assert claim_codes(read_by_ocr=True, scan_notice=NOTICE, notices=["Other"]) == [
        "missing_scan_notice"
    ]
    assert claim_codes(read_by_ocr=True, scan_notice=NOTICE, notices=[NOTICE]) == []


def test_claim_item_text_is_not_the_notice() -> None:
    items = [ClaimTextItem("a", NOTICE)]
    got = check_claim_plan(items, read_by_ocr=True, scan_notice=NOTICE)
    assert "missing_scan_notice" in [v.code for v in got]
