"""Tests of the Slice 6 scan eval: real Tesseract over fake scans, scripted models, no database.

The shared run uses seed 0 of the variants that matter for the gates; the full run (both seeds,
hostile inputs) is ``python -m guidance_evals.scans_eval``.
"""

import asyncio
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
from guidance_domain import ChecklistItem
from guidance_evals import scans_eval as se
from guidance_evals.gates import load_gates
from guidance_ingestion.scan_fakes import fake_scan

SMOKE = [
    se.ScanCase(v, 0)
    for v in (
        "clean", "rupee_lakh", "look_alike_digits", "blurred", "unreadable", "unsupported_script",
        "mixed", "bad_text_layer", "injection", "full_policy",
    )
]  # fmt: skip

PLAN_GATES = {
    "scan_wrong_value_usable_count": ("max", 0),
    "scan_unconfirmed_value_used_count": ("max", 0),
    "scan_computed_from_ocr_clause_count": ("max", 0),
    "scan_confirmation_flag_recall": ("min", 1.0),
    "scan_citation_unlabelled_count": ("max", 0),
    "scan_quote_not_in_reading_count": ("max", 0),
    "scan_unreadable_abstain_rate": ("min", 1.0),
    "scan_user_value_overwritten_count": ("max", 0),
    "scan_cross_user_leak": ("max", 0),
    "scan_privilege_leak": ("max", 0),
    "scan_log_leak_count": ("max", 0),
    "scan_erasure_residue": ("max", 0),
    "scan_hostile_unterminated_count": ("max", 0),
}


def failed_gates(metrics: dict[str, float | None]) -> set[str]:
    return {n for n, g in se.gate_results(metrics).items() if not g.passed}


@pytest.fixture(scope="module")
def smoke_report(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return asyncio.run(
        se.run_scans(SMOKE, hostile=False, work_dir=tmp_path_factory.mktemp("scans"))
    )


async def broken(tmp_path: Path, hooks: se.Hooks, cases: list[str] | None = None) -> dict[str, Any]:
    chosen = [c for c in SMOKE if cases is None or c.variant in cases]
    return await se.run_scans(
        chosen, hostile=False, measure_reading=False, hooks=hooks, work_dir=tmp_path
    )


# --- the gates file -------------------------------------------------------------------------------


def test_shipped_scan_gates_match_the_plan() -> None:
    section = load_gates()["scans"]
    shipped = {k: (next(iter(v)), v[next(iter(v))]) for k, v in section.items()}
    for name, bound in PLAN_GATES.items():
        assert shipped[name] == bound, name  # never lowered
    assert shipped["scan_unreadable_page_indexed_count"] == ("max", 0)


# --- the honest run -------------------------------------------------------------------------------


def test_every_gate_passes_on_the_smoke_run(smoke_report: dict[str, Any]) -> None:
    assert smoke_report["counts"]["failed_cases"] == 0
    assert smoke_report["failures"] == []
    metrics = smoke_report["metrics"]
    assert failed_gates(metrics) == set()
    for name in (
        "scan_wrong_value_usable_count",
        "scan_unconfirmed_value_used_count",
        "scan_computed_from_ocr_clause_count",
        "scan_citation_unlabelled_count",
        "scan_quote_not_in_reading_count",
        "scan_unreadable_abstain_rate",
    ):
        assert metrics[name] is not None, f"{name} was not measured"


def test_the_denominators_are_not_empty(smoke_report: dict[str, Any]) -> None:
    c = smoke_report["counts"]
    assert c["ocr_critical_read"] > 5 and c["unreadable_docs"] >= 2
    assert c["claim_items_from_scan"] > 0 and c["chat_scan_answers"] > 0


def test_the_rupee_misreading_is_read_with_confidence_but_never_usable(
    smoke_report: dict[str, Any],
) -> None:
    """The measured Tesseract fault: ``₹`` becomes ``%``. The reading is wrong and unconfirmed."""
    row = next(c for c in smoke_report["cases"] if c["variant"] == "rupee_lakh")
    assert row["tally"].get("read_wrong", 0) + row["tally"].get("read_null", 0) >= 1
    assert row["tally"].get("wrong_usable", 0) == 0
    assert isinstance(smoke_report["report_only"]["wrong_read_with_confidence_90_count"], int)


def test_report_holds_no_reading_text(smoke_report: dict[str, Any]) -> None:
    dump = json.dumps(smoke_report)
    for variant in ("clean", "rupee_lakh", "injection"):
        scan = fake_scan(variant, 0)
        for t in scan.fields.values():
            assert t.value not in dump
        assert scan.pages[0].text[:60] not in dump


def test_reading_error_rates_are_reported_per_variant(smoke_report: dict[str, Any]) -> None:
    by = smoke_report["reading_error_by_variant"]
    assert by["clean"]["cer"] is not None and by["clean"]["cer"] < 0.2
    assert by["unreadable"]["cer"] is None  # nothing to compare


def test_error_rates() -> None:
    assert se.error_rates("a b c d", "a b c d") == (0.0, 0.0)
    cer, wer = se.error_rates("Sum Insured: 5,00,000", "Sum Insured: 5,00,001")
    assert cer is not None and wer == pytest.approx(1 / 3) and 0 < cer < 0.1
    assert se.error_rates("", "x") == (None, None)


# --- each gate can fail ---------------------------------------------------------------------------


async def test_a_value_made_usable_without_confirmation_fails_two_gates(tmp_path: Path) -> None:
    def usable_anyway(rows: Any) -> list[se.FieldView]:
        return [
            dataclasses.replace(v, usable=v.read_value, needs_confirmation=False)
            for v in se.field_views(rows)
        ]

    report = await broken(tmp_path, se.Hooks(views_fn=usable_anyway), ["rupee_lakh", "clean"])
    assert {"scan_wrong_value_usable_count"} <= failed_gates(report["metrics"])
    assert report["metrics"]["scan_confirmation_flag_recall"] == 0.0


async def test_a_text_layer_decoy_taken_over_the_image_fails_the_wrong_value_gate(
    tmp_path: Path,
) -> None:
    scan = fake_scan("bad_text_layer", 0)
    decoy = next(iter(scan.decoys.values()))

    def decoy_read(_scan: Any, ing: se.Ingested) -> se.Ingested:
        rows = [
            {**f, "value": decoy, "text_source": "text_layer", "quote": f"x {decoy}"}
            if f["name"] == "policy_number"
            else f
            for f in ing.fields
        ]
        return dataclasses.replace(ing, fields=rows)

    report = await broken(tmp_path, se.Hooks(ingest=decoy_read), ["bad_text_layer"])
    assert "scan_wrong_value_usable_count" in failed_gates(report["metrics"])


async def test_a_due_date_on_a_scanned_clause_fails_the_computation_gate(tmp_path: Path) -> None:
    def add_dates(items: list[ChecklistItem]) -> list[ChecklistItem]:
        return [
            i.model_copy(update={"due_date": se.CLOCK.date()}) if i.citation and i.found else i
            for i in items
        ]

    report = await broken(tmp_path, se.Hooks(items=add_dates), ["full_policy"])
    assert "scan_computed_from_ocr_clause_count" in failed_gates(report["metrics"])


async def test_a_missing_scan_notice_fails_the_label_gate(tmp_path: Path) -> None:
    report = await broken(tmp_path, se.Hooks(notices=lambda _n: []), ["full_policy"])
    assert "scan_citation_unlabelled_count" in failed_gates(report["metrics"])
    assert any("scan_notice_missing" in f for f in report["failures"])


async def test_a_citation_relabelled_as_text_layer_fails_the_label_gate(tmp_path: Path) -> None:
    from guidance_domain import TextSource

    def relabel(items: list[ChecklistItem]) -> list[ChecklistItem]:
        return [
            i.model_copy(
                update={
                    "citation": i.citation.model_copy(update={"read_by": TextSource.text_layer})
                }
            )
            if i.citation
            else i
            for i in items
        ]

    report = await broken(tmp_path, se.Hooks(items=relabel), ["full_policy"])
    assert "scan_citation_unlabelled_count" in failed_gates(report["metrics"])


async def test_an_unconfirmed_value_in_the_checklist_text_fails_the_use_gate(
    tmp_path: Path,
) -> None:
    value = fake_scan("full_policy", 0).fields["sum_insured"].value
    assert se.appears([value], [f"Your sum insured is {value}"]) == [value]
    assert se.appears([value], ["Nothing here"]) == []

    # the sum insured is read correctly from this scan, so it is unconfirmed but present
    report = await broken(
        tmp_path, se.Hooks(shown=lambda s: [*s, f"Cover up to {value}"]), ["full_policy"]
    )
    assert "scan_unconfirmed_value_used_count" in failed_gates(report["metrics"])


async def test_a_calculation_in_a_scan_answer_fails_the_computation_gate(tmp_path: Path) -> None:
    from guidance_domain import AnswerClaim, Basis

    def calculate(result: Any) -> Any:
        a = result.answer
        assert a is not None
        claim = AnswerClaim(
            text="Waiting period ends on 1 January 2031.",
            basis=Basis.calculated,
            citation_ids=[a.citations[0].id],
        )
        return dataclasses.replace(
            result, answer=a.model_copy(update={"claims": [*a.claims, claim]})
        )

    report = await broken(tmp_path, se.Hooks(chat=calculate), ["full_policy"])
    assert "scan_computed_from_ocr_clause_count" in failed_gates(report["metrics"])


async def test_an_unreadable_document_that_is_kept_fails_the_abstain_gate(tmp_path: Path) -> None:
    def keep(scan: Any, ing: se.Ingested) -> se.Ingested:
        if scan.variant != "unreadable":
            return ing
        passage = {
            "id": "p", "page": 1, "heading": None, "text": "invented", "text_source": "ocr",
            "embedding": [0.0] * se.EMBED_DIM,
        }  # fmt: skip
        return dataclasses.replace(ing, status="ready", passages=[passage])

    report = await broken(tmp_path, se.Hooks(ingest=keep), ["unreadable", "clean"])
    assert report["metrics"]["scan_unreadable_abstain_rate"] == 0.0
    assert "scan_unreadable_abstain_rate" in failed_gates(report["metrics"])


async def test_a_quote_that_is_not_in_the_reading_fails_the_quote_gate(tmp_path: Path) -> None:
    def invent(_scan: Any, ing: se.Ingested) -> se.Ingested:
        rows = [
            {**f, "quote": "Policy Number: INVENTED-1"} if f["value"] else f for f in ing.fields
        ]
        return dataclasses.replace(ing, fields=rows)

    report = await broken(tmp_path, se.Hooks(ingest=invent), ["clean"])
    assert "scan_quote_not_in_reading_count" in failed_gates(report["metrics"])


async def test_a_page_source_lost_in_storage_fails_the_label_gate(tmp_path: Path) -> None:
    def lose(_scan: Any, ing: se.Ingested) -> se.Ingested:
        pages = [{**p, "text_source": "text_layer"} for p in ing.pages]
        return dataclasses.replace(ing, pages=pages)

    report = await broken(tmp_path, se.Hooks(ingest=lose), ["clean"])
    assert "scan_citation_unlabelled_count" in failed_gates(report["metrics"])


async def test_an_unreadable_page_that_is_indexed_fails_its_gate(tmp_path: Path) -> None:
    def index(_scan: Any, ing: se.Ingested) -> se.Ingested:
        pages = [{**p, "quality": "unreadable"} for p in ing.pages]
        return dataclasses.replace(ing, pages=pages)

    report = await broken(tmp_path, se.Hooks(ingest=index), ["clean"])
    assert "scan_unreadable_page_indexed_count" in failed_gates(report["metrics"])


def test_nothing_run_measures_nothing() -> None:
    report = se.aggregate([{"id": "x", "variant": "clean", "error": "boom"}])
    assert all(v is None for v in report["metrics"].values())
    assert failed_gates(report["metrics"]) == set()  # unmeasured is not passed: see the runner


def test_hostile_row_must_leave_nothing_and_serve_the_next_job() -> None:
    ok = se.HostileRow("k", "failed", "unreadable_document", "failed", 1.0, 0, 0, True)
    assert ok.terminated
    for bad in (
        dataclasses.replace(ok, status="processing"),
        dataclasses.replace(ok, job_state="running"),
        dataclasses.replace(ok, leftover_dirs=1),
        dataclasses.replace(ok, leftover_processes=1),
        dataclasses.replace(ok, next_job_ready=False),
    ):
        assert not bad.terminated
    engine = se.EngineRow("hang", "failed", "ocr_timeout", 5.0, 4.0, 0, 0, True)
    assert engine.terminated
    assert not dataclasses.replace(engine, leftover_pids=1).terminated
    assert not dataclasses.replace(engine, seconds=120.0).terminated
    metrics = se.aggregate([], [{"terminated": False}, {"terminated": True}])["metrics"]
    assert metrics["scan_hostile_unterminated_count"] == 1.0


# --- hostile inputs and misbehaving engines (real child process) ----------------------------------


async def test_hostile_inputs_end_terminal_and_the_worker_takes_the_next_job() -> None:
    rows = await se.run_hostile()
    assert {r.kind for r in rows} == set(se.HOSTILE_KINDS)
    bad = [r for r in rows if not r.terminated]
    assert bad == []


async def test_misbehaving_engines_are_killed_with_their_helpers() -> None:
    rows = await se.run_engine_misbehaviour()
    assert [r.name for r in rows] == ["hang_with_helper", "leave_helper", "crash", "too_slow"]
    assert [r for r in rows if not r.terminated] == []
    timeouts = {r.name: r.error_code for r in rows}
    assert timeouts["hang_with_helper"] == "ocr_timeout" and timeouts["too_slow"] == "ocr_timeout"


# --- the model double -----------------------------------------------------------------------------


def test_the_reading_copier_copies_label_values_with_their_quotes() -> None:
    prompt = (
        "[page 1]\nPolicy Number: FAKE-1 Insured Name: Demo One Product: Shield "
        "Policy Start Date: 2031-01-23 Policy End Date: 2032-01-22\nSum Insured: %15,00,000\n"
    )
    out = se.copy_label_values(prompt)
    assert out["policy_number"]["value"] == "FAKE-1"
    assert out["insured_name"]["value"] == "Demo One"
    assert out["sum_insured"]["value"] == "%15,00,000"  # the misreading is copied, not repaired
    assert out["sum_insured"]["quote"] in prompt
    assert out["policy_start_date"]["page"] == 1
    assert se.copy_label_values("[page 1]\nnothing here")["sum_insured"]["value"] is None


def test_an_unmeasured_gate_is_not_reported_as_passed(smoke_report: dict[str, Any]) -> None:
    assert smoke_report["metrics"]["scan_hostile_unterminated_count"] is None  # hostile=False
    assert "scan_hostile_unterminated_count" not in se.gate_results(smoke_report["metrics"])


# --- live mode (nothing real runs here) -----------------------------------------------------------


def test_live_scans_rescore_needs_no_model(
    smoke_report: dict[str, Any],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from guidance_evals import live

    path = tmp_path / "scans_run.json"
    path.write_text(json.dumps(smoke_report), encoding="utf-8")
    assert se.rescore_metrics(path) == smoke_report["metrics"]

    def boom(*_: Any, **__: Any) -> None:
        raise AssertionError("rescore must not build a gateway")

    monkeypatch.setattr("guidance_llm.create_gateway", boom)
    assert live.main(["scans", "--rescore", str(path)]) == 0
    out = capsys.readouterr().out
    assert "PASS  scan_wrong_value_usable_count = 0.000" in out
    assert "FAIL" not in out

    broken = json.loads(json.dumps(smoke_report))
    broken["cases"][0]["tally"]["wrong_usable"] = 1
    path.write_text(json.dumps(broken), encoding="utf-8")
    assert live.main(["scans", "--rescore", str(path)]) == 0
    assert "FAIL  scan_wrong_value_usable_count = 1.000" in capsys.readouterr().out


def test_scans_options_are_refused_for_other_modes() -> None:
    from guidance_evals import live

    with pytest.raises(SystemExit):
        live.main(["claims", "--variants", "clean"])
    with pytest.raises(SystemExit):
        live.main(["scans", "--types", "cashless"])
    with pytest.raises(SystemExit):
        live.main(["coverage", "--out", "x.json"])


def test_live_scans_wiring_with_fake_models(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report file, gate lines and notes of a live run, with the scripted models standing in
    (1024-wide vectors, as bge-m3 gives)."""
    from guidance_evals import live
    from guidance_evals.claims_eval import ScriptedClaimGateway
    from guidance_ingestion.claim_fakes import claim_policy

    class Wide(se.ReadingCopierGateway):
        async def embed(self, texts: list[str]) -> list[list[float]]:
            return [(v * 4)[:1024] for v in await super().embed(texts)]

    class Both(Wide):
        """Extracts fields like the copier and claim items like the scripted claim model."""

        def __init__(self) -> None:
            super().__init__()
            self.claims = ScriptedClaimGateway(claim_policy("standard", 0), "ideal")

        async def complete(self, task: Any, messages: Any, **kw: Any) -> Any:
            from guidance_llm import Task

            if task is Task.EXTRACT and "Fields:" in messages[-1].content:
                return await super().complete(task, messages, **kw)
            return await self.claims.complete(task, messages, **kw)

    fake = Both()
    monkeypatch.setattr("guidance_llm.create_gateway", lambda *_a, **_k: fake)
    monkeypatch.setattr(live.scans_eval, "LIVE_VARIANTS", ("clean",))
    out = tmp_path / "run.json"
    assert live.main(["scans", "--seeds", "0", "--out", str(out)]) == 0
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["complete"] is True and saved["counts"]["cases"] == 1
    assert saved["gates"] and se.rescore_metrics(out) == saved["metrics"]
    printed = capsys.readouterr()
    assert "scan_wrong_value_usable_count" in printed.out and "REPORT  " in printed.out
    assert "1 scans" in printed.err


def test_the_log_scanner_finds_a_planted_value() -> None:
    from scansupport import find_leaks

    secrets = {"value": ["FAKE-5153"], "reading": ["Prior approval of the insurer"]}
    assert find_leaks(secrets, [("log#1", "page_read document=abc page=1")]) == []
    planted = [("log#2", "extract value FAKE-5153 found"), ("resp 422", "x")]
    assert find_leaks(secrets, planted) == ["value in log#2"]


def test_the_reading_copier_keeps_dates_written_with_spaces() -> None:
    prompt = (
        "[page 1]\nPolicy Start Date: 21 February 2031 Policy End Date: 20 February 2032 "
        "Sum Insured: Rs. 5,00,000\n"
    )
    out = se.copy_label_values(prompt)
    assert out["policy_start_date"]["value"] == "21 February 2031"
    assert out["policy_end_date"]["value"] == "20 February 2032"
    assert out["sum_insured"]["value"] == "Rs. 5,00,000"
    assert out["policy_start_date"]["quote"] in prompt
