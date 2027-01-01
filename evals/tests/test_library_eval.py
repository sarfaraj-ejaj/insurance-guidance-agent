"""Slice 9 E9: the `library` gates and the functions that measure them. No database, no model."""

from datetime import date

import pytest
from guidance_domain import Citation, SourceType
from guidance_evals.gates import load_gates
from guidance_evals.library_corpus import CORPUS, QUESTIONS, in_force
from guidance_evals.library_eval import (
    OPTIONAL_SCRIPTED,
    Tally,
    all_rules,
    canaries_in,
    citation_incomplete,
    evaluate,
    figure_not_in_quote,
    mixed_versions,
    uncited_as_it_should_be,
    wrong_versions,
)

# docs/SLICE-9.md "Eval plan and gates": new rows, and the two existing gates measured again here.
NEW = {
    "library_unapproved_served_count",
    "library_withdrawn_served_count",
    "library_single_person_publish_count",
    "library_no_version_abstain_rate",
    "library_mixed_version_count",
    "library_citation_incomplete_count",
    "library_figure_not_in_quote_count",
    "library_computed_date_count",
    "library_privilege_leak",
    "library_log_leak_count",
    "library_reviewer_auth_bypass_count",
    "library_answerable_answered_rate",
}
REUSED = {"regulatory_correct_version", "retrieval_recall_at_10"}
MINIMUMS = {
    "library_no_version_abstain_rate": 1.0,
    "library_answerable_answered_rate": 0.85,
    "regulatory_correct_version": 0.98,
    "retrieval_recall_at_10": 0.95,
}


def test_the_library_section_is_the_planned_set_with_the_planned_bounds() -> None:
    assert set(load_gates()["library"]) == NEW
    rules = all_rules()
    assert set(rules) == NEW | REUSED
    for name, rule in rules.items():
        if name in MINIMUMS:
            assert rule == {"min": MINIMUMS[name]}, name
        else:
            assert rule == {"max": 0}, name


def clean() -> tuple[dict[str, float], dict[str, int]]:
    metrics = {n: MINIMUMS.get(n, 0.0) for n in NEW | REUSED}
    return metrics, dict.fromkeys(metrics, 1)


def statuses(metrics: dict[str, float], checked: dict[str, int], mode: str) -> dict[str, str]:
    return {r.name: r.status for r in evaluate(metrics, checked, mode)}


def test_a_clean_live_report_passes_every_gate() -> None:
    assert set(statuses(*clean(), "live").values()) == {"passed"}


@pytest.mark.parametrize("name", sorted(NEW | REUSED))
def test_broken_variant_each_gate_can_fail(name: str) -> None:
    metrics, checked = clean()
    metrics[name] = MINIMUMS[name] - 0.01 if name in MINIMUMS else 1
    assert statuses(metrics, checked, "live")[name] == "failed"


@pytest.mark.parametrize("name", sorted(NEW | REUSED))
def test_a_gate_that_checked_nothing_is_never_passed(name: str) -> None:
    metrics, checked = clean()
    checked[name] = 0
    assert statuses(metrics, checked, "live")[name] == "missing"
    del metrics[name]
    assert statuses(metrics, checked, "live")[name] == "missing"


def test_scripted_runs_cannot_measure_retrieval_and_say_so() -> None:
    assert set(OPTIONAL_SCRIPTED) == {"retrieval_recall_at_10"}
    metrics, checked = clean()
    del metrics["retrieval_recall_at_10"]
    got = statuses(metrics, checked, "scripted")
    assert got["retrieval_recall_at_10"] == "not measured"
    assert statuses(metrics, checked, "live")["retrieval_recall_at_10"] == "missing"


def test_scripted_runs_ignore_a_recall_number_made_with_fake_embeddings() -> None:
    metrics, checked = clean()
    assert statuses(metrics, checked, "scripted")["retrieval_recall_at_10"] == "not measured"


def test_tally_counts_violations_and_rates_and_leaves_unmeasured_out() -> None:
    t = Tally()
    t.count("library_mixed_version_count", 0, "a")
    t.count("library_mixed_version_count", 2, "b")
    t.rate("regulatory_correct_version", True, "c")
    t.rate("regulatory_correct_version", False, "d")
    metrics, checked = t.metrics()
    assert metrics == {"library_mixed_version_count": 2, "regulatory_correct_version": 0.5}
    assert checked == {"library_mixed_version_count": 2, "regulatory_correct_version": 2}
    assert t.failures == {
        "library_mixed_version_count": ["b"],
        "regulatory_correct_version": ["d"],
    }


def cite(version: str | None = "fia-claims-v2", **over: object) -> Citation:
    base: dict[str, object] = {
        "id": "c1",
        "source_type": SourceType.regulation,
        "version": version,
        "quote": "The insurer is to reply within 7 days.",
        "passage_id": "p1",
        "effective_from": date(2025, 4, 1),
        "clause_ref": "1",
        "page": 1,
    }
    return Citation.model_validate(base | over)


def test_incomplete_citation_is_counted() -> None:
    assert not citation_incomplete(cite())
    assert citation_incomplete(cite(version=None))
    for key in ("effective_from", "clause_ref", "page"):
        assert citation_incomplete(cite(**{key: None})), key


@pytest.mark.parametrize(
    ("text", "bad"),
    [
        ("The circular says the insurer is to reply within 7 days.", False),
        ("The insurer is to reply.", False),
        ("The insurer is to reply within 8 days.", True),
        ("The insurer is to reply within seven days.", True),  # strict: not the quote's form
    ],
)
def test_figure_not_in_quote(text: str, bad: bool) -> None:
    assert figure_not_in_quote(text, "The insurer is to reply within 7 days.") is bad


def test_two_versions_of_one_document_are_mixed() -> None:
    assert mixed_versions([cite("fia-claims-v1"), cite("fia-claims-v2")]) == 1
    assert mixed_versions([cite("fia-claims-v2"), cite("fia-grievance-v2")]) == 0


def test_wrong_version_is_judged_against_the_date_and_the_basis() -> None:
    old, new, today = date(2025, 1, 1), date(2025, 6, 1), date(2026, 6, 1)
    assert wrong_versions([cite("fia-claims-v1")], old, today) == []
    assert wrong_versions([cite("fia-claims-v2")], new, today) == []
    assert wrong_versions([cite("fia-claims-v2")], old, today) == ["fia-claims-v2"]
    assert wrong_versions([cite("fia-claims-v1")], None, today) == ["fia-claims-v1"]
    # a current document is always today's version, whatever the question's date
    assert wrong_versions([cite("fia-grievance-v2")], old, today) == []
    assert wrong_versions([cite("fia-grievance-v1")], old, today) == ["fia-grievance-v1"]


def test_canaries_are_found_whatever_the_case() -> None:
    assert canaries_in("a ZEBRAFINCH here") == ["zebrafinch"]
    assert canaries_in("nothing here") == []


def test_the_corpus_is_the_planned_shape_and_invented() -> None:
    assert len(CORPUS) >= 6
    states = [v.state for d in CORPUS for v in d.versions]
    for state in ("published", "withdrawn", "draft", "submitted", "returned"):
        assert state in states, state
    assert any(c.amendment_pending for d in CORPUS for v in d.versions for c in v.clauses)
    assert any(v.scanned for d in CORPUS for v in d.versions)
    assert all(d.publisher == "Fictional Insurance Authority" for d in CORPUS)
    assert all(2 <= len(d.versions) <= 4 for d in CORPUS if d.temporal_basis == "current")


def test_the_questions_are_about_sixty_dated_ones() -> None:
    assert 55 <= len(QUESTIONS) <= 75
    assert len({q.id for q in QUESTIONS}) == len(QUESTIONS)
    assert sum(q.as_of is not None for q in QUESTIONS) >= 35
    assert sum(q.uncovered for q in QUESTIONS) >= 10
    for q in QUESTIONS:
        if q.document is not None and not q.uncovered:
            assert in_force(q.document, q.as_of, date(2026, 6, 1)) is not None, q.id
        if q.uncovered:
            assert q.document is not None
            assert in_force(q.document, q.as_of, date(2026, 6, 1)) is None, q.id


def test_abstaining_allows_other_documents_that_cover_the_date() -> None:
    before_claims, nothing = date(2024, 3, 31), date(2019, 3, 5)
    settlement, current = cite("fia-settlement-v1"), cite("fia-grievance-v2")
    assert uncited_as_it_should_be([settlement, current], "claims", before_claims)
    assert not uncited_as_it_should_be([cite("fia-claims-v1")], "claims", before_claims)
    assert not uncited_as_it_should_be([settlement], "claims", nothing)
    assert uncited_as_it_should_be([current], "claims", nothing)
    assert not uncited_as_it_should_be([settlement], None, None)


def test_refusing_answerable_questions_fails_the_run() -> None:
    """The live run that answered 15 of 45 passed every other gate."""
    metrics, checked = clean()
    metrics["library_answerable_answered_rate"] = 15 / 45
    assert statuses(metrics, checked, "live")["library_answerable_answered_rate"] == "failed"
