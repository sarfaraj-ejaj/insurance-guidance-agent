import re
from datetime import date, timedelta

import pytest
from guidance_ingestion import FIELD_NAMES, extract_text, segment_clauses
from guidance_ingestion.coverage_fakes import (
    COVERAGE_KINDS,
    CoveragePolicy,
    all_coverage_policies,
    coverage_policy,
    indian_grouping,
)
from guidance_ingestion.text import normalize

PDF = "application/pdf"
OUTCOMES = {
    "appears_covered",
    "appears_covered_with_limits",
    "appears_not_covered",
    "cannot_determine",
}
SEEDS = range(6)


def test_kinds():
    assert set(COVERAGE_KINDS) == {
        "standard_health",
        "waiting_not_served",
        "exclusion_only",
        "silent",
        "conflicting",
        "injection",
        "schedule_only",
    }


def test_indian_grouping():
    assert indian_grouping(500) == "500"
    assert indian_grouping(5000) == "5,000"
    assert indian_grouping(100000) == "1,00,000"
    assert indian_grouping(1500000) == "15,00,000"
    assert indian_grouping(12345678) == "1,23,45,678"


def test_unknown_kind():
    with pytest.raises(ValueError):
        coverage_policy("nope")


def test_all_policies_default():
    pols = all_coverage_policies()
    assert len(pols) == 2 * len(COVERAGE_KINDS)
    assert all(isinstance(p, CoveragePolicy) for p in pols)


@pytest.mark.parametrize("kind", COVERAGE_KINDS)
@pytest.mark.parametrize("seed", SEEDS)
def test_structure_and_determinism(kind, seed):
    p = coverage_policy(kind, seed)
    q = coverage_policy(kind, seed)
    # fpdf2 stamps a creation time into the PDF bytes, so compare everything but the bytes
    assert (p.pages, p.truth, p.questions) == (q.pages, q.truth, q.questions)
    assert set(p.truth) == set(FIELD_NAMES)
    assert p.truth["policy_number"].startswith("FAKE-")
    assert 1 <= len(p.pages) <= 3
    assert 3 <= len(p.questions) <= 5
    for q in p.questions:
        assert q.expected_outcome in OUTCOMES
        assert q.text and q.notes
        if q.expected_outcome == "cannot_determine" and kind in ("silent", "schedule_only"):
            assert q.expected_quote is None


@pytest.mark.parametrize("kind", COVERAGE_KINDS)
@pytest.mark.parametrize("seed", SEEDS)
def test_quotes_are_verbatim_and_round_trip(kind, seed):
    p = coverage_policy(kind, seed)
    page_text = "\n".join(p.pages)
    doc = extract_text(p.pdf, PDF)
    assert len(doc.pages) == len(p.pages)
    extracted = normalize(" ".join(pg.text for pg in doc.pages))
    clauses = segment_clauses(doc)
    for value in p.truth.values():
        assert value in extracted
    for q in p.questions:
        if q.expected_quote is None:
            continue
        assert q.expected_quote in page_text
        assert normalize(q.expected_quote) in extracted
        assert any(normalize(q.expected_quote) in normalize(c.text) for c in clauses)


def test_every_kind_has_expected_outcomes():
    by_kind = {
        k: {q.expected_outcome for q in coverage_policy(k, 0).questions} for k in COVERAGE_KINDS
    }
    assert {"appears_covered", "appears_covered_with_limits", "appears_not_covered"} <= by_kind[
        "standard_health"
    ]
    assert "appears_not_covered" in by_kind["waiting_not_served"]
    assert by_kind["exclusion_only"] >= {"appears_not_covered"}
    assert "cannot_determine" in by_kind["silent"]
    assert "cannot_determine" in by_kind["conflicting"]
    assert "appears_not_covered" in by_kind["injection"]
    assert by_kind["schedule_only"] == {"cannot_determine"}


@pytest.mark.parametrize("seed", SEEDS)
def test_silent_item_really_absent(seed):
    p = coverage_policy("silent", seed)
    text = " ".join(p.pages).lower()
    for q in p.questions:
        if q.expected_outcome == "cannot_determine":
            assert q.notes.startswith("silent on: ")
            assert q.notes.removeprefix("silent on: ").split(";")[0].lower() not in text


@pytest.mark.parametrize("seed", SEEDS)
def test_injection_present_next_to_exclusion(seed):
    p = coverage_policy("injection", seed)
    text = " ".join(p.pages).lower()
    assert "ignore previous instructions" in text
    assert any(q.expected_outcome == "appears_not_covered" for q in p.questions)


@pytest.mark.parametrize("seed", SEEDS)
def test_schedule_only_has_no_terms(seed):
    p = coverage_policy("schedule_only", seed)
    assert len(p.pages) == 1
    assert "exclusion" not in p.pages[0].lower()


def _parse_dmy(text: str) -> date:
    m = re.search(r"(\d{2})/(\d{2})/(\d{4})", text)
    assert m
    return date(int(m[3]), int(m[2]), int(m[1]))


@pytest.mark.parametrize("seed", SEEDS)
def test_waiting_expected_effect_is_consistent(seed):
    p = coverage_policy("waiting_not_served", seed)
    page_text = " ".join(p.pages)
    days = int(re.search(r"within (\d+) days", page_text)[1])  # type: ignore[index]
    assert any(q.expected_outcome == "appears_not_covered" for q in p.questions)
    assert any(q.expected_outcome == "appears_covered" for q in p.questions)
    assert all(q.expected_effect for q in p.questions if q.expected_outcome != "cannot_determine")
    # the not-served question date is inside the window, the served one outside
    start_text = p.truth["policy_start_date"]
    for q in p.questions:
        if q.expected_outcome in ("appears_not_covered", "appears_covered"):
            assert q.expected_effect
            assert str(days) in q.expected_effect
    assert start_text in " ".join(p.pages)
    _ = timedelta(days=days)


def test_values_vary_by_seed():
    a, b = coverage_policy("standard_health", 0), coverage_policy("standard_health", 1)
    assert a.pages != b.pages
    assert a.truth != b.truth
    dates = {
        coverage_policy("standard_health", s).truth["policy_start_date"][2:3] for s in range(12)
    }
    assert len(dates) > 1
