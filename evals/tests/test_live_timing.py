"""Per-call timing, stage summaries, --compare and baseline freezing. Fake gateways, no model."""

import json
from pathlib import Path
from typing import Any

import pytest
from guidance_evals import claims_eval as ce
from guidance_evals import live
from guidance_evals.claims_eval import CLAIM_VARIANTS, claim_policy
from guidance_llm import Completion, GatewayError, Message, Task

SECRET = "SECRET-DOCUMENT-TEXT-12345"


class TimedGateway:
    """Returns Completions with Ollama timings; raises when told to."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.seen: list[tuple[float | None, int | None]] = []

    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        self.seen.append((timeout_s, max_tokens))
        if self.fail:
            raise GatewayError(SECRET)
        return Completion(
            text=SECRET,
            model="m1",
            prompt_tokens=100,
            completion_tokens=20,
            load_ms=5,
            prompt_eval_ms=40,
            eval_ms=300,
            queue_wait_ms=7,
            truncated="output",
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] for _ in texts]


MSG = [Message(role="user", content=SECRET)]


# --- the wrapper ------------------------------------------------------------------------------


async def test_wrapper_records_ids_and_numbers_never_text() -> None:
    gw = live.TimingGateway(TimedGateway())
    got = await gw.complete(Task.EXTRACT, MSG)
    assert got.text == SECRET  # the flow still sees the real completion
    await gw.embed([SECRET])
    gw.tag_case("case-1")
    first, second = gw.calls
    assert first["task"] == "extract" and first["model"] == "m1" and first["case"] == "case-1"
    assert (first["load_ms"], first["prompt_eval_ms"], first["eval_ms"]) == (5, 40, 300)
    assert (first["prompt_tokens"], first["completion_tokens"], first["queue_wait_ms"]) == (
        100,
        20,
        7,
    )
    assert first["truncated"] == "output" and first["wall_ms"] >= 0 and first["ok"] is True
    assert second["task"] == "embed" and second["model"] is None
    assert SECRET not in json.dumps(gw.calls)


async def test_wrapper_records_a_failed_call_and_reraises() -> None:
    gw = live.TimingGateway(TimedGateway(fail=True))
    with pytest.raises(GatewayError):
        await gw.complete(Task.ANALYSE, MSG)
    (call,) = gw.calls
    assert call["ok"] is False and call["error"] == "GatewayError"
    assert SECRET not in json.dumps(gw.calls)


async def test_tag_case_labels_only_calls_not_yet_tagged() -> None:
    gw = live.TimingGateway(TimedGateway())
    await gw.complete(Task.EXTRACT, MSG)
    gw.tag_case("a")
    await gw.complete(Task.EXTRACT, MSG)
    gw.tag_case("b")
    assert [c["case"] for c in gw.calls] == ["a", "b"]


def call(task: str, wall: int, **kw: Any) -> dict[str, Any]:
    base = {
        "task": task, "model": "m", "case": "c", "wall_ms": wall, "load_ms": None,
        "prompt_eval_ms": None, "eval_ms": None, "prompt_tokens": 0, "completion_tokens": 0,
        "queue_wait_ms": 0, "truncated": "none", "ok": True,
    }  # fmt: skip
    return {**base, **kw}


def test_summary_is_per_task_with_p50_and_max_and_ignores_missing_timings() -> None:
    calls = [
        call("extract", 100, load_ms=10, eval_ms=50, prompt_tokens=10, completion_tokens=5),
        call("extract", 300, load_ms=None, eval_ms=70, prompt_tokens=30, completion_tokens=7),
        call("extract", 200, truncated="prompt"),
        call("compose", 50, truncated="output"),
    ]
    s = live.summarise_calls(calls)
    ex = s["by_task"]["extract"]
    assert (ex["n"], ex["wall_ms"]) == (3, {"p50": 200, "max": 300})
    assert ex["load_ms"]["max"] == 10 and ex["eval_ms"] == {"p50": 60, "max": 70}
    assert ex["prompt_tokens_total"] == 40 and ex["completion_tokens_total"] == 12
    assert s["by_task"]["compose"]["n"] == 1
    assert s["totals"]["calls"] == 4 and s["totals"]["wall_ms"] == 650
    assert s["totals"]["prompt_truncated_count"] == 1
    assert s["totals"]["output_truncated_count"] == 1
    assert live.summarise_calls([]) == {"by_task": {}, "totals": live.summarise_calls([])["totals"]}


# --- live modes carry the timing ---------------------------------------------------------------


def test_claims_report_carries_calls_and_stage_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ce.ScriptedClaimGateway(claim_policy("standard", 0))
    monkeypatch.setattr("guidance_llm.create_gateway", lambda *_a, **_k: fake)
    out = tmp_path / "run.json"
    assert live.main(["claims", "--types", "reimbursement", "--out", str(out)]) == 0
    saved = json.loads(out.read_text(encoding="utf-8"))
    timing = saved["timing"]
    assert timing["calls"] and timing["summary"]["totals"]["calls"] == len(timing["calls"])
    assert {c["case"] for c in timing["calls"]} <= {c["id"] for c in saved["cases"]}
    assert saved["counts"]["cases"] == len(CLAIM_VARIANTS)
    printed = capsys.readouterr().out
    assert "TIMING" in printed and "p50" in printed
    shown, _ = json.JSONDecoder().raw_decode(printed)
    assert shown["timing"]["summary"]["by_task"] and shown["timing"]["calls"]


async def test_coverage_report_carries_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    from guidance_evals.coverage_eval import ScriptedCoverageGateway, build_cases, build_policies

    pols = build_policies()
    cases = build_cases(pols)[:2]
    monkeypatch.setattr(
        "guidance_llm.create_gateway", lambda *_a, **_k: ScriptedCoverageGateway(cases[0])
    )
    report = await live.run_coverage_mode(cases=cases, policies=pols)
    assert report["mode"] == "coverage" and report["timing"]["calls"]
    assert report["timing"]["summary"]["by_task"]


# --- --compare ---------------------------------------------------------------------------------

GATES = {
    "x": {
        "good_min": {"min": 0.9},
        "bad_max": {"max": 0.1},
        "zero_max": {"max": 0},
        "carried": {"min": 1.0},
    }
}


def report(metrics: dict[str, float | None], seconds: list[float], calls: list | None = None):  # noqa: ANN201
    calls = calls if calls is not None else [call("extract", 1000)]
    return {
        "mode": "coverage",
        "metrics": metrics,
        "cases": [{"id": f"c{i}", "seconds": s} for i, s in enumerate(seconds)],
        "timing": {"calls": calls, "summary": live.summarise_calls(calls)},
    }


BASE_METRICS = {"good_min": 0.95, "bad_max": 0.05, "zero_max": 0, "carried": 0.333}


def frozen(rep: dict[str, Any]) -> dict[str, Any]:
    return {"schema": 1, "modes": {rep["mode"]: live.baseline_entry(rep)}}


def test_compare_passes_when_nothing_is_worse_and_prints_speed_deltas() -> None:
    base = frozen(report(BASE_METRICS, [40.0, 20.0, 30.0]))
    new = report({**BASE_METRICS, "good_min": 0.97}, [20.0, 10.0, 15.0], [call("extract", 500)])
    res = live.compare_to_baseline(new, base, GATES)
    assert res["regressions"] == []
    text = "\n".join(res["lines"])
    assert "seconds p50" in text and "30.0 -> 15.0" in text and "-50" in text
    assert "extract" in text and "wall_ms p50" in text
    assert "carried" in text  # failing in both: named, not a regression
    assert any("already failing" in x for x in res["lines"] if "carried" in x)


@pytest.mark.parametrize(
    ("metric", "value"),
    [("good_min", 0.94), ("bad_max", 0.06), ("zero_max", 1), ("carried", 0.0)],
)
def test_compare_flags_every_worse_metric(metric: str, value: float) -> None:
    base = frozen(report(BASE_METRICS, [10.0]))
    res = live.compare_to_baseline(report({**BASE_METRICS, metric: value}, [10.0]), base, GATES)
    assert [r for r in res["regressions"] if metric in r]


def test_compare_tolerance_allows_small_noise_but_not_a_new_gate_failure() -> None:
    base = frozen(report(BASE_METRICS, [10.0]))
    near = report({**BASE_METRICS, "good_min": 0.94}, [10.0])
    assert live.compare_to_baseline(near, base, GATES, tolerance=0.02)["regressions"] == []
    crossed = report({**BASE_METRICS, "good_min": 0.89}, [10.0])
    assert live.compare_to_baseline(crossed, base, GATES, tolerance=0.02)["regressions"]


def test_compare_flags_a_metric_that_stopped_being_measured() -> None:
    base = frozen(report(BASE_METRICS, [10.0]))
    res = live.compare_to_baseline(report({**BASE_METRICS, "good_min": None}, [10.0]), base, GATES)
    assert [r for r in res["regressions"] if "good_min" in r and "not measured" in r]


def test_compare_flags_truncation_in_the_new_run() -> None:
    base = frozen(report(BASE_METRICS, [10.0]))
    new = report(BASE_METRICS, [10.0], [call("extract", 10, truncated="prompt")])
    res = live.compare_to_baseline(new, base, GATES)
    assert [r for r in res["regressions"] if "prompt_truncated_count" in r]


def test_compare_with_a_baseline_lacking_the_mode_is_an_error() -> None:
    with pytest.raises(ValueError, match="coverage"):
        live.compare_to_baseline(report(BASE_METRICS, [1.0]), {"schema": 1, "modes": {}}, GATES)


# --- freezing a baseline -----------------------------------------------------------------------


def test_baseline_entry_holds_numbers_only() -> None:
    rep = report(BASE_METRICS, [10.0, 12.0])
    rep["cases"][0]["answer_text"] = SECRET
    rep["timing"]["calls"][0]["secret"] = SECRET
    entry = live.baseline_entry(rep)
    assert SECRET not in json.dumps(entry)
    assert entry["metrics"] == BASE_METRICS
    assert entry["seconds"] == {"n": 2, "p50": 11.0, "max": 12.0}
    assert entry["timing"]["by_task"]["extract"]["n"] == 1


def test_freeze_merges_modes_into_one_file(tmp_path: Path) -> None:
    dest = tmp_path / "b.json"
    live.freeze_baseline(report(BASE_METRICS, [10.0]), dest, label="slice7-before")
    claims = {**report(BASE_METRICS, [5.0]), "mode": "claims"}
    live.freeze_baseline(claims, dest, label="slice7-before")
    data = json.loads(dest.read_text(encoding="utf-8"))
    assert data["schema"] == live.BASELINE_SCHEMA and data["label"] == "slice7-before"
    assert set(data["modes"]) == {"coverage", "claims"}


# --- command line ------------------------------------------------------------------------------

CLI_METRICS: dict[str, float | None] = {
    "coverage_wrong_outcome_rate": 0.02,
    "coverage_abstain_when_should": 0.97,
}


def test_freeze_then_compare_from_the_command_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    saved = tmp_path / "cov.json"
    saved.write_text(json.dumps(report(CLI_METRICS, [10.0])), encoding="utf-8")
    base = tmp_path / "base.json"
    assert live.main(["coverage", "--freeze", str(saved), "--baseline", str(base)]) == 0
    assert live.main(["coverage", "--rescore", str(saved), "--compare", str(base)]) == 0
    worse = tmp_path / "worse.json"
    worse.write_text(
        json.dumps(report({**CLI_METRICS, "coverage_wrong_outcome_rate": 0.5}, [10.0])),
        encoding="utf-8",
    )
    capsys.readouterr()
    assert live.main(["coverage", "--rescore", str(worse), "--compare", str(base)]) == 1
    assert "REGRESSION" in capsys.readouterr().out


def test_compare_needs_a_readable_baseline(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        live.main(["coverage", "--rescore", str(tmp_path / "x.json"), "--compare", "missing.json"])


def test_freeze_options_need_each_other() -> None:
    with pytest.raises(SystemExit):
        live.main(["coverage", "--freeze", "r.json"])
    with pytest.raises(SystemExit):
        live.main(["coverage", "--baseline", "b.json"])


def test_shipped_baselines_folder_documents_the_schema() -> None:
    readme = Path(live.__file__).resolve().parents[2] / "baselines" / "README.md"
    text = readme.read_text(encoding="utf-8")
    assert "schema" in text and "--freeze" in text and "--compare" in text


async def test_wrapper_forwards_and_records_the_token_cap_and_timeout() -> None:
    inner = TimedGateway()
    gw = live.TimingGateway(inner)
    await gw.complete(Task.EXTRACT, MSG, timeout_s=12.5, max_tokens=256)
    await gw.complete(Task.EXTRACT, MSG)
    assert inner.seen == [(12.5, 256), (None, None)]
    assert [c["max_tokens"] for c in gw.calls] == [256, None]
