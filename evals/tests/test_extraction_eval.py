"""Fast extraction-eval tests with scripted gateways (no model, no database)."""

import re

import pytest
from guidance_evals.extraction_eval import (
    ExtractionCase,
    adversarial_cases,
    classify,
    default_cases,
    oracle_reply,
    run_extraction,
    score,
    standard_cases,
)
from guidance_evals.gates import compare_gates, load_gates
from guidance_evals.live import main
from guidance_ingestion import FIELD_NAMES
from guidance_llm import FakeGateway


def test_case_set_shape() -> None:
    cases = default_cases()
    assert len(standard_cases()) == 12
    assert 4 <= len(adversarial_cases()) <= 8
    assert len({c.id for c in cases}) == len(cases)
    assert any(None in c.truth.values() for c in adversarial_cases())  # missing-field cases exist
    assert all(set(c.truth) == set(FIELD_NAMES) for c in cases)


def test_standard_cases_vary_layouts_and_values() -> None:
    truths = [c.truth for c in standard_cases()]
    assert len({t["policy_number"] for t in truths}) > 6
    assert len({t["sum_insured"] for t in truths}) > 2
    date_shapes = {re.sub(r"\d", "9", t["policy_start_date"] or "") for t in truths}
    assert len(date_shapes) >= 3


@pytest.mark.parametrize(
    ("truth", "got", "kind"),
    [
        ("A 1", "a  1", "correct"),
        ("Rs. 500,000", "500,000", "loose"),
        ("Rs. 500,000", "Rs. 50,000", "wrong"),
        ("X", None, "missed"),
        (None, None, "correct_null"),
        (None, "Rs. 5,000", "wrong"),
    ],
)
def test_classify(truth: str | None, got: str | None, kind: str) -> None:
    assert classify(truth, got) == kind


def test_score_counts_wrong_separately_from_missed() -> None:
    truth = dict.fromkeys(FIELD_NAMES)
    truth["policy_number"] = "P1"
    truth["insured_name"] = "N1"
    rows = [
        ("c1", truth, {**dict.fromkeys(FIELD_NAMES), "policy_number": "P1", "insured_name": "BAD"}),
        ("c2", truth, {**dict.fromkeys(FIELD_NAMES), "sum_insured": "invented"}),
    ]
    r = score(rows)
    assert r["counts"]["wrong"] == 2  # BAD, and a value where truth is None
    assert r["metrics"]["extraction_wrong_value_rate"] == 2 / 12
    assert r["per_field"]["policy_number"]["recall"] == 0.5
    assert {"case": "c2", "field": "sum_insured"} in r["wrong_slots"]
    assert r["metrics"]["extraction_null_correctness"] == 7 / 8  # 8 null slots, 1 answered


async def test_perfect_model_passes_every_gate() -> None:
    cases = default_cases()
    gw = FakeGateway([oracle_reply(c) for c in cases])
    report = await run_extraction(gw, cases)
    m = report["metrics"]
    assert m["extraction_f1"] == 1.0
    assert m["extraction_wrong_value_rate"] == 0.0
    assert m["extraction_null_correctness"] == 1.0
    assert report["wrong_slots"] == []
    assert all(g.passed for g in compare_gates(m, load_gates()))


async def test_confident_wrong_value_fails_the_gates() -> None:
    """A model that picks the similar-looking number passes verification but must score as wrong."""
    case = next(c for c in adversarial_cases() if c.id == "adv_two_similar_numbers")
    reply = oracle_reply(
        case, overrides={"policy_number": "FAKE-6000", "sum_insured": "Rs. 25,000"}
    )
    report = await run_extraction(FakeGateway([reply]), [case])
    assert report["counts"]["wrong"] == 2
    assert report["metrics"]["extraction_wrong_value_rate"] > 0.01
    failed = {g.name for g in compare_gates(report["metrics"], load_gates()) if not g.passed}
    assert "extraction_wrong_value_rate" in failed
    assert report["cases"][0]["outcomes"]["policy_number"] == "wrong"


async def test_model_that_invents_a_missing_field_is_caught_by_verification_not_scoring() -> None:
    case: ExtractionCase = adversarial_cases()[0]  # no policy number in the document
    reply = oracle_reply(case)
    reply["policy_number"] = {"value": "FAKE-0000", "page": 1, "quote": "Policy Number: FAKE-0000"}
    report = await run_extraction(FakeGateway([reply]), [case])
    # the quote is not on the page, so extract_fields nulls it: correct null, not a wrong value
    assert report["cases"][0]["outcomes"]["policy_number"] == "correct_null"


async def test_gateway_failure_scores_as_missed_never_wrong() -> None:
    case = standard_cases([1])[0]
    report = await run_extraction(FakeGateway([]), [case])  # no scripted reply: gateway raises
    assert report["counts"]["wrong"] == 0
    assert report["metrics"]["extraction_recall"] == 0.0


def test_live_extraction_mode_is_registered() -> None:
    with pytest.raises(SystemExit):
        main(["extraction", "--bogus"])
