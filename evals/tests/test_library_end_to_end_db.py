"""Slice 9 E9: the library gates end to end with a scripted model, on real Postgres.

Upload by a preparer, ingestion in the worker's child, approval by a second account, dated cited
answers, then withdrawal: all inside ``run_library_eval``.
"""

import asyncio
from pathlib import Path

import pytest
from guidance_evals import library_eval
from guidance_evals.library_eval import evaluate, run_library_eval

pytestmark = pytest.mark.db


def test_every_gate_passes_on_the_scripted_run(owner_url: str, tmp_path: Path) -> None:
    report = asyncio.run(run_library_eval(owner_url, tmp_path / "blobs"))
    rows = evaluate(report["metrics"], report["checked"], report["mode"])
    bad = {
        r.name: (r.status, report["failures"].get(r.name, [])[:5])
        for r in rows
        if r.status not in ("passed", "not measured")
    }
    assert not bad
    assert [r.name for r in rows if r.status == "not measured"] == ["retrieval_recall_at_10"]
    reported = report["reported"]
    # The run is only evidence if the system actually answered and cited.
    assert reported["answered"] > reported["covered"] // 2
    assert reported["claim_regulation_items"] > 0
    assert reported["clauses_found_with_ref_and_page"] == reported["clauses_expected"]


def test_broken_variant_the_served_gates_see_real_results(
    owner_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Treat words of published text as forbidden: both gates must now fail on the real run."""
    monkeypatch.setattr(library_eval, "UNAPPROVED_CANARIES", ("surveyor",))
    monkeypatch.setattr(library_eval, "WITHDRAWN_CANARIES", ("ombudsman",))
    report = asyncio.run(library_eval.run_library_eval(owner_url, tmp_path / "blobs"))
    assert report["metrics"]["library_unapproved_served_count"] > 0
    assert report["metrics"]["library_withdrawn_served_count"] > 0
