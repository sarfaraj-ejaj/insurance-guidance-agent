"""Slice 6, D6: nothing is computed from clause text read by OCR; the quote is still shown."""

from datetime import date

import pytest
from guidance_domain import (
    ChecklistItem,
    ClaimType,
    Outcome,
    PageQuality,
    Passage,
    SourceType,
    TextSource,
)
from guidance_reasoning import (
    SCAN_NOTICE,
    UNREADABLE_PAGES_NOTICE,
    Analysis,
    Candidate,
    ClaimDates,
    ClauseEffect,
    ClauseFinding,
    build_plan,
    render,
    scan_block,
    verify_analysis,
    verify_candidates,
)
from guidance_reasoning import claim_wording as w
from guidance_reasoning.analysis import MISSING_POOR_SCAN, MISSING_SCAN_PERIOD

SUB = "Claims must be submitted within 30 days from the date of discharge."
SUB_15 = "Claims must be submitted within 15 days from the date of discharge."
DATES = ClaimDates(discharge=date(2027, 1, 1))
WAIT = "Knee surgery has a waiting period of 24 months from inception."
COVER = "Knee surgery is covered under this policy."


def P(
    pid: str,
    text: str,
    source: TextSource = TextSource.ocr,
    quality: PageQuality = PageQuality.good,
) -> Passage:
    return Passage(
        id=pid, source_id="doc_1", title="Your uploaded document", section="page 1",
        text=text, source_type=SourceType.user_policy, text_source=source, quality=quality,
    )  # fmt: skip


def submission(*passages: Passage) -> ChecklistItem:
    cands = [
        Candidate(topic_code="submission_window", passage_id=p.id, quote=p.text) for p in passages
    ]
    evidence = verify_candidates(cands, list(passages))
    items = build_plan(ClaimType.reimbursement, evidence, [], DATES)
    return next(i for i in items if i.item_code == "submission_window")


def test_no_rule_or_due_date_from_scan_but_quote_shown() -> None:
    item = submission(P("p1", SUB))
    assert item.found and item.rule is None and item.due_date is None
    assert item.citation is not None
    assert item.citation.quote == SUB and item.citation.read_by is TextSource.ocr
    r = render(item)
    assert r.quote == SUB
    assert r.detail == w.SCAN_DETAIL
    assert r.due_note == w.DUE_SCAN


def test_text_layer_unchanged() -> None:
    item = submission(P("p1", SUB, TextSource.text_layer))
    assert item.due_date == date(2027, 1, 31) and item.rule is not None
    assert item.citation is not None and item.citation.read_by is TextSource.text_layer
    assert render(item).detail != w.SCAN_DETAIL


def test_text_layer_evidence_preferred_over_scan_with_same_rule() -> None:
    scan = P("p1", "Claims must be filed within 30 days from the date of discharge.")
    item = submission(scan, P("p2", SUB, TextSource.text_layer))
    assert item.due_date == date(2027, 1, 31)
    assert item.citation is not None and item.citation.quote == SUB
    assert item.citation.read_by is TextSource.text_layer


def test_scan_disagreeing_with_text_layer_is_a_labelled_conflict() -> None:
    item = submission(P("p1", SUB_15), P("p2", SUB, TextSource.text_layer))
    assert item.conflict and item.rule is None and item.due_date is None
    assert item.citation is not None and item.citation.read_by is TextSource.ocr
    r = render(item)
    assert r.detail == w.SCAN_CONFLICT_DETAIL and r.due_note is None


def test_render_never_shows_a_date_for_a_scan_citation() -> None:
    item = submission(P("p1", SUB, TextSource.text_layer))
    assert item.citation is not None
    cit = item.citation.model_copy(update={"read_by": TextSource.ocr})
    assert render(item.model_copy(update={"citation": cit})).due_note == w.DUE_SCAN


def finding(pid: str, quote: str, effect: ClauseEffect) -> ClauseFinding:
    return ClauseFinding(passage_id=pid, quote=quote, effect=effect)


def test_verify_analysis_stamps_source_and_overrides_the_claimed_one() -> None:
    a = Analysis(
        outcome=Outcome.appears_covered, findings=[finding("p1", COVER, ClauseEffect.covers)]
    )
    out = verify_analysis(a, [P("p1", COVER, quality=PageQuality.good)])
    assert out.findings[0].read_by is TextSource.ocr
    assert out.outcome is Outcome.appears_covered  # a good scan may support an outcome


def test_waiting_period_from_scan_cannot_determine() -> None:
    a = Analysis(
        outcome=Outcome.appears_covered,
        findings=[
            finding("p1", COVER, ClauseEffect.covers),
            finding("p2", WAIT, ClauseEffect.waiting_period),
        ],
    )
    out = verify_analysis(a, [P("p1", COVER, TextSource.text_layer), P("p2", WAIT)])
    assert out.outcome is Outcome.cannot_determine
    assert MISSING_SCAN_PERIOD in out.missing
    assert len(out.findings) == 2  # quotes are still shown
    text = verify_analysis(
        a, [P("p1", COVER, TextSource.text_layer), P("p2", WAIT, TextSource.text_layer)]
    )
    assert text.outcome is Outcome.appears_covered_with_limits


def test_poor_page_never_alone_supports_an_outcome() -> None:
    a = Analysis(
        outcome=Outcome.appears_covered, findings=[finding("p1", COVER, ClauseEffect.covers)]
    )
    out = verify_analysis(a, [P("p1", COVER, quality=PageQuality.poor)])
    assert out.outcome is Outcome.cannot_determine and MISSING_POOR_SCAN in out.missing


@pytest.mark.parametrize(
    ("outcome", "effects", "blocked"),
    [
        (Outcome.appears_covered, [(ClauseEffect.covers, PageQuality.poor)], True),
        (
            Outcome.appears_covered,
            [(ClauseEffect.covers, PageQuality.poor), (ClauseEffect.covers, PageQuality.good)],
            False,
        ),
        (
            Outcome.appears_not_covered,
            [(ClauseEffect.excludes, PageQuality.poor), (ClauseEffect.other, PageQuality.good)],
            True,
        ),
        (Outcome.appears_covered_with_limits, [(ClauseEffect.limits, PageQuality.poor)], True),
        (Outcome.cannot_determine, [(ClauseEffect.covers, PageQuality.poor)], False),
    ],
)
def test_scan_block_poor(
    outcome: Outcome, effects: list[tuple[ClauseEffect, PageQuality]], blocked: bool
) -> None:
    findings = [
        ClauseFinding(passage_id="p", quote="q", effect=e, read_by=TextSource.ocr, quality=q)
        for e, q in effects
    ]
    assert (scan_block(outcome, findings) is not None) is blocked


@pytest.mark.parametrize("text", [SCAN_NOTICE, UNREADABLE_PAGES_NOTICE, w.DUE_SCAN, w.SCAN_DETAIL])
def test_scan_templates_are_checked_with_the_rest(text: str) -> None:
    assert text in w.ALL_TEMPLATES
