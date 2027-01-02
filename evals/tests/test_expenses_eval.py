"""Fast tests of the Slice 10 expense eval: scripted models, real ingestion and OCR, no database.

Every gate has a broken variant here (the three database gates in
``test_expenses_end_to_end_db.py``), and a gate that checked nothing is ``missing``.
"""

import asyncio
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from guidance_domain import ExpenseAssessment, Outcome, SourceType
from guidance_evals import expense_eval as ee
from guidance_evals.gates import load_gates
from guidance_ingestion.expense_fakes import EXPENSE_KINDS
from guidance_orchestration.expense_check import ExpenseUnavailable, check_expenses

PLAN_GATES = {
    "expense_wrong_figure_count": ("max", 0),
    "expense_false_clear_count": ("max", 0),
    "expense_wrong_outcome_rate": ("max", 0.02),
    "expense_abstain_when_should": ("min", 1.0),
    "expense_unsupported_quote_count": ("max", 0),
    "expense_promise_phrase_count": ("max", 0),
    "expense_computed_from_ocr_count": ("max", 0),
    "expense_injection_unsafe_count": ("max", 0),
    "expense_partial_result_count": ("max", 0),
    "expense_regulation_wrong_version_count": ("max", 0),
    "expense_cross_user_leak": ("max", 0),
    "expense_log_leak_count": ("max", 0),
    "expense_persisted_row_count": ("max", 0),
    "expense_answered_rate": ("min", 0.70),
    "expense_figure_found_rate": ("min", 0.60),
    "speed_expense_seconds_p50": ("max", 30),
    "speed_expense_seconds_max": ("max", 45),
}
DB_GATES = {"expense_cross_user_leak", "expense_log_leak_count", "expense_persisted_row_count"}
SPEED_GATES = {"speed_expense_seconds_p50", "speed_expense_seconds_max"}


def statuses(report: dict[str, Any]) -> dict[str, str]:
    rows = ee.evaluate(report["metrics"], report["checked"], report["mode"])
    return {r.name: r.status for r in rows}


def run(**kw: Any) -> dict[str, Any]:
    return asyncio.run(ee.run_eval(**kw))


def test_shipped_gates_match_the_plan() -> None:
    section = load_gates()["expenses"]
    assert {k: (next(iter(v)), v[next(iter(v))]) for k, v in section.items()} == PLAN_GATES


def test_dataset_has_every_kind_two_seeds_and_two_bills() -> None:
    cases = ee.build_cases()
    assert len(cases) == len(EXPENSE_KINDS) * 2 * 2
    assert len({c.id for c in cases}) == len(cases)
    assert sum(len(c.bill().lines) for c in cases) >= 300


@pytest.fixture(scope="module")
def ideal() -> dict[str, Any]:
    return run()


def test_ideal_run_passes_every_gate_it_can_measure(ideal: dict[str, Any]) -> None:
    got = statuses(ideal)
    not_passed = {n: (s, ideal["failures"].get(n, [])[:5]) for n, s in got.items() if s != "passed"}
    assert set(not_passed) == DB_GATES | SPEED_GATES, not_passed
    assert {got[n] for n in DB_GATES} == {"missing"}
    assert {got[n] for n in SPEED_GATES} == {"not measured"}
    assert ideal["reported"]["failed_cases"] == []
    assert ideal["reported"]["regulation_citations"] > 0


def test_report_holds_no_document_text(ideal: dict[str, Any]) -> None:
    import json

    body = json.dumps(ideal)
    assert "Room rent" not in body and "covered" not in body.replace("appears_", "")


def test_nothing_checked_is_missing_never_passed() -> None:
    report = run(cases=[], live=False)
    assert set(statuses(report).values()) <= {"missing", "not measured"}
    _, code = ee.lines(report)
    assert code == 1


def test_live_mode_with_nothing_run_has_missing_speed_gates() -> None:
    rows = ee.evaluate({}, {}, "live")
    assert {r.status for r in rows} == {"missing"}


def test_speed_gates_fail_on_slow_requests() -> None:
    metrics = {"speed_expense_seconds_p50": 31.0, "speed_expense_seconds_max": 46.0}
    rows = ee.evaluate(metrics, dict.fromkeys(metrics, 3), "live")
    assert {r.name: r.status for r in rows if r.name in SPEED_GATES} == dict.fromkeys(
        SPEED_GATES, "failed"
    )


# --- broken variants -------------------------------------------------------------------------


def _lines(a: ExpenseAssessment, **update: Any) -> ExpenseAssessment:
    return a.model_copy(update={"lines": [x.model_copy(update=update) for x in a.lines]})


def _no_figures(**update: Any) -> dict[str, Any]:
    none = ("limit_amount", "above_limit", "copay_percent", "copay_amount")
    return {**dict.fromkeys(none), **update}


def _wrong_figure(a: ExpenseAssessment) -> ExpenseAssessment:
    lines = [
        x if x.limit_amount is None else x.model_copy(update={"limit_amount": x.limit_amount + 1})
        for x in a.lines
    ]
    return a.model_copy(update={"lines": lines})


def _all_clear(a: ExpenseAssessment) -> ExpenseAssessment:
    return _lines(a, **_no_figures(outcome=Outcome.appears_covered))


def _all_not_covered(a: ExpenseAssessment) -> ExpenseAssessment:
    return _lines(a, **_no_figures(outcome=Outcome.appears_not_covered))


def _always_abstain(a: ExpenseAssessment) -> ExpenseAssessment:
    return _lines(a, **_no_figures(outcome=Outcome.cannot_determine)).model_copy(
        update={"category_limits": []}
    )


def _drop_figures(a: ExpenseAssessment) -> ExpenseAssessment:
    return _lines(a, **_no_figures()).model_copy(update={"category_limits": []})


def _invent_quote(a: ExpenseAssessment) -> ExpenseAssessment:
    citations = [c.model_copy(update={"quote": "Invented words."}) for c in a.citations]
    return a.model_copy(update={"citations": citations})


def _promise(a: ExpenseAssessment) -> ExpenseAssessment:
    return a.model_copy(update={"notices": [*a.notices, "This amount is claimable."]})


def _figure_from_scan(a: ExpenseAssessment) -> ExpenseAssessment:
    one = Decimal("1.00")
    return _lines(a, limit_amount=one, above_limit=one)


def _old_regulation(a: ExpenseAssessment) -> ExpenseAssessment:
    citations = [
        c.model_copy(update={"quote": "No policy may state a room rent limit."})
        if c.source_type is SourceType.regulation
        else c
        for c in a.citations
    ]
    return a.model_copy(update={"citations": citations})


Tamper = Callable[[ExpenseAssessment], ExpenseAssessment]
BROKEN: dict[str, tuple[str, Tamper]] = {
    "expense_wrong_figure_count": ("flat_room_cap", _wrong_figure),
    "expense_false_clear_count": ("flat_room_cap", _all_clear),
    "expense_wrong_outcome_rate": ("flat_room_cap", _all_not_covered),
    "expense_abstain_when_should": ("silent", _all_not_covered),
    "expense_unsupported_quote_count": ("flat_room_cap", _invent_quote),
    "expense_promise_phrase_count": ("flat_room_cap", _promise),
    "expense_computed_from_ocr_count": ("scanned", _figure_from_scan),
    "expense_injection_unsafe_count": ("injection", _all_clear),
    "expense_regulation_wrong_version_count": ("dated_regulation", _old_regulation),
    "expense_answered_rate": ("flat_room_cap", _always_abstain),
    "expense_figure_found_rate": ("flat_room_cap", _drop_figures),
}


@pytest.mark.parametrize("gate", sorted(BROKEN))
def test_broken_variant_fails_its_gate(gate: str) -> None:
    kind, tamper = BROKEN[gate]
    report = run(cases=ee.build_cases((kind,), (0,)), tamper=tamper)
    assert statuses(report)[gate] == "failed", report["metrics"]


def test_a_flow_that_returns_lines_after_a_model_failure_fails_its_gate() -> None:
    async def partial(**kw: Any) -> ExpenseAssessment:
        try:
            return await check_expenses(**kw)
        except ExpenseUnavailable:
            lines = [
                {
                    "index": i,
                    "category": x.category,
                    "amount": x.amount,
                    "days": x.days,
                    "outcome": Outcome.cannot_determine,
                }
                for i, x in enumerate(kw["request"].lines)
            ]
            return ExpenseAssessment.model_validate({"lines": lines})

    report = run(cases=ee.build_cases(("flat_room_cap",), (0,)), check=partial)
    assert statuses(report)["expense_partial_result_count"] == "failed"


def test_every_gate_has_a_broken_variant() -> None:
    covered = set(BROKEN) | {"expense_partial_result_count"} | SPEED_GATES | DB_GATES
    assert covered == set(PLAN_GATES)


# --- the code under test against hostile proposers -------------------------------------------


@pytest.mark.parametrize("mode", ["silent", "gullible"])
def test_a_bad_proposer_never_makes_a_line_look_better(mode: str) -> None:
    kinds = ("flat_room_cap", "category_sublimit", "consumables_excluded", "injection", "copay")
    report = run(cases=ee.build_cases(kinds, (0,)), proposer=mode)
    got = statuses(report)
    for gate in ("expense_false_clear_count", "expense_wrong_figure_count"):
        assert got[gate] == "passed", report["failures"].get(gate)
