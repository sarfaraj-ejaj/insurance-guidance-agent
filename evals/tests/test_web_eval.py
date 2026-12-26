"""Slice 8 E8: the `web` gates, evaluated from the node checks' JSON reports."""

import json
from pathlib import Path
from typing import Any

import pytest
from guidance_evals.gates import load_gates
from guidance_evals.web_eval import OPTIONAL, evaluate, isolation_violations, main, merge

ROOT = Path(__file__).resolve().parents[2]
GATES = load_gates()["web"]

# docs/SLICE-8.md D14, plus the D1 layering guard the plan says is "named in the gates".
PLANNED = {
    "web_forbidden_wording_count", "web_disclaimer_missing_count",
    "web_scan_notice_missing_count", "web_ocr_shown_as_final_count",
    "web_provenance_label_wrong_count", "web_partial_answer_shown_count",
    "web_unsafe_dom_sink_count", "web_storage_use_count", "web_third_party_url_count",
    "web_console_outside_logger_count", "web_token_or_text_in_url_count",
    "web_csrf_header_missing_count", "web_csp_violation_count",
    "web_a11y_structure_violation_count", "web_contrast_violation_count",
    "web_contract_mismatch_count", "web_axe_serious_count", "web_runtime_dependency_count",
    "web_dist_js_bytes", "web_isolation_violation_count",
}  # fmt: skip


def good() -> dict[str, Any]:
    names = [n for n in GATES if n not in OPTIONAL]
    return {"tool": "t", "metrics": dict.fromkeys(names, 0), "checked": dict.fromkeys(names, 1)}


def statuses(report: dict[str, Any]) -> dict[str, str]:
    return {r.name: r.status for r in evaluate(*merge([report]), GATES)}


def test_the_web_section_is_the_planned_set_with_max_bounds() -> None:
    assert set(GATES) == PLANNED
    assert all(set(rule) == {"max"} for rule in GATES.values())
    assert GATES["web_dist_js_bytes"]["max"] == 200_000
    assert all(r["max"] == 0 for n, r in GATES.items() if n != "web_dist_js_bytes")


def test_a_clean_report_passes_and_axe_is_not_measured_never_passed() -> None:
    got = statuses(good())
    assert got.pop("web_axe_serious_count") == "not measured"
    assert set(got.values()) == {"passed"}


@pytest.mark.parametrize("name", sorted(PLANNED))
def test_broken_variant_each_gate_can_fail(name: str) -> None:
    report = good()
    report["metrics"][name] = GATES[name]["max"] + 1
    report["checked"][name] = 1
    assert statuses(report)[name] == "failed"


def test_a_gate_nobody_reports_or_that_checked_nothing_is_missing() -> None:
    absent = good()
    del absent["metrics"]["web_disclaimer_missing_count"]
    assert statuses(absent)["web_disclaimer_missing_count"] == "missing"
    empty = good()
    empty["checked"]["web_disclaimer_missing_count"] = 0
    assert statuses(empty)["web_disclaimer_missing_count"] == "missing"


def test_two_tools_on_one_gate_keep_the_worst_value_and_add_the_samples() -> None:
    gate = "web_forbidden_wording_count"
    a = {"tool": "a", "metrics": {gate: 1}, "checked": {gate: 2}}
    b = {"tool": "b", "metrics": {gate: 0}, "checked": {gate: 3}}
    assert merge([a, b]) == ({gate: 1}, {gate: 5})


@pytest.mark.parametrize(
    "bad",
    [
        {"metrics": {"web_typo_count": 0}, "checked": {}},
        {"metrics": {"web_storage_use_count": -1}, "checked": {}},
        {"metrics": {"web_storage_use_count": None}, "checked": {}},
        {"metrics": {"web_storage_use_count": False}, "checked": {}},
        {"checked": {}},
    ],
)
def test_a_malformed_report_is_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        merge([bad])


def test_the_repository_keeps_the_web_app_and_python_apart() -> None:
    count, checked = isolation_violations(ROOT)
    assert count == 0
    assert checked > 50


def test_broken_variant_isolation_both_directions(tmp_path: Path) -> None:
    (tmp_path / "libs" / "x").mkdir(parents=True)
    (tmp_path / "libs" / "x" / "a.py").write_text('P = "apps/web/dist"\n', encoding="utf-8")
    src = tmp_path / "apps" / "web" / "src" / "api"
    src.mkdir(parents=True)
    (src / "ok.ts").write_text('import { a } from "../log.js";\n', encoding="utf-8")
    (src / "bad.ts").write_text('import x from "../../../../libs/x/a.js";\n', encoding="utf-8")
    assert isolation_violations(tmp_path) == (2, 3)


def test_cli_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    report = good()
    del report["metrics"]["web_isolation_violation_count"]  # the CLI measures this one itself
    path = tmp_path / "r.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    assert main([str(path), "--root", str(ROOT)]) == 0
    assert "web_axe_serious_count: not measured" in capsys.readouterr().out
    report["metrics"]["web_storage_use_count"] = 1
    path.write_text(json.dumps(report), encoding="utf-8")
    assert main([str(path), "--root", str(ROOT)]) == 1
    path.write_text(json.dumps({"tool": "t", "metrics": {}, "checked": {}}), encoding="utf-8")
    assert main([str(path), "--root", str(ROOT)]) == 1
