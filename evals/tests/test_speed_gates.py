"""Slice 7 speed gates: each one is shown able to fail with a broken gateway double. No model."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

import pytest
from guidance_evals import live
from guidance_evals.gates import compare_gates, load_gates
from guidance_evals.speed import speed_metrics
from guidance_llm import Completion, GatewayTimeout, Message, Task

MSG = [Message(role="user", content="x")]
SPEED = load_gates()["speed"]


class Double:
    """A gateway double: every call returns the same Completion fields, or times out."""

    def __init__(self, *, timeout: bool = False, **fields: Any) -> None:
        self.timeout = timeout
        self.fields = {"text": "{}", "model": "llama3.1:8b", "load_ms": 20, **fields}

    async def complete(self, task: Task, messages: list[Message], **_kw: Any) -> Completion:
        if self.timeout:
            raise GatewayTimeout("too slow")
        return Completion(**self.fields)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] for _ in texts]


async def run(double: Double, n: int = 10, mode: str = "coverage", seconds: float = 5.0) -> Any:
    """A fake live report built through the real TimingGateway and summary code."""
    gw = live.TimingGateway(double)
    for _ in range(n):
        with contextlib.suppress(GatewayTimeout):
            await gw.complete(Task.ANALYSE, MSG)
    gw.tag_case("c")
    cases = [{"id": f"c{i}", "seconds": seconds} for i in range(n)]
    return {"mode": mode, "metrics": {}, "cases": cases, "timing": live.timing_block(gw)}


def failing(report: dict[str, Any]) -> set[str]:
    results = compare_gates(speed_metrics(report), {"speed": SPEED})
    return {r.name for r in results if not r.passed}


def measured(report: dict[str, Any]) -> set[str]:
    return {r.name for r in compare_gates(speed_metrics(report), {"speed": SPEED})}


def test_gates_yaml_has_the_planned_bounds() -> None:
    assert SPEED["speed_coverage_seconds_p50"] == {"max": 30}
    assert SPEED["speed_coverage_seconds_max"] == {"max": 45}
    assert SPEED["speed_claims_seconds_p50"] == {"max": 30}
    for name in (
        "speed_prompt_truncated_count",
        "speed_output_truncated_count",
        "speed_over_budget_count",
    ):
        assert SPEED[name] == {"max": 0}
    assert "max" in SPEED["speed_load_ms_total"]


async def test_a_healthy_run_passes_every_speed_gate() -> None:
    rep = await run(Double())
    assert failing(rep) == set()
    assert {"speed_coverage_seconds_p50", "speed_load_ms_total"} <= measured(rep)


async def test_only_the_modes_own_seconds_gates_are_measured() -> None:
    cov, claims = await run(Double()), await run(Double(), mode="claims")
    assert "speed_claims_seconds_p50" not in measured(cov)
    assert "speed_coverage_seconds_p50" not in measured(claims)
    assert "speed_claims_seconds_p50" in measured(claims)


async def test_a_double_that_reloads_the_model_each_call_fails_the_load_gate() -> None:
    rep = await run(Double(load_ms=12_000))  # 10 calls x 12 s
    assert failing(rep) == {"speed_load_ms_total"}


async def test_a_prompt_truncating_double_fails_its_gate() -> None:
    rep = await run(Double(truncated="prompt"))
    assert failing(rep) == {"speed_prompt_truncated_count"}


async def test_an_output_truncating_double_fails_its_gate() -> None:
    rep = await run(Double(truncated="output"))
    assert failing(rep) == {"speed_output_truncated_count"}


async def test_a_double_that_times_out_fails_the_over_budget_gate() -> None:
    rep = await run(Double(timeout=True))
    assert "speed_over_budget_count" in failing(rep)


async def test_a_call_longer_than_its_task_budget_is_over_budget() -> None:
    rep = await run(Double())
    rep["timing"]["calls"][0]["wall_ms"] = 10**9
    assert speed_metrics(rep)["speed_over_budget_count"] == 1


@pytest.mark.parametrize(
    ("mode", "seconds", "gate"),
    [
        ("coverage", 31.0, "speed_coverage_seconds_p50"),
        ("claims", 31.0, "speed_claims_seconds_p50"),
    ],
)
async def test_slow_cases_fail_the_p50_gates(mode: str, seconds: float, gate: str) -> None:
    assert gate in failing(await run(Double(), mode=mode, seconds=seconds))


async def test_one_very_slow_case_fails_only_the_max_gates() -> None:
    cov = await run(Double())
    cov["cases"][3]["seconds"] = 46.0
    assert failing(cov) == {"speed_coverage_seconds_max"}
    claims = await run(Double(), mode="claims")
    claims["cases"][3]["seconds"] = 61.0
    assert failing(claims) == {"speed_claims_seconds_max"}


async def test_errored_cases_are_not_counted_as_fast() -> None:
    rep = await run(Double())
    rep["cases"].append({"id": "bad", "seconds": 999.0, "error": "X"})
    assert failing(rep) == set()  # same rule as the baseline's seconds summary


# --- --compare evaluates the speed gates -------------------------------------------------------


def frozen_before(mode: str) -> dict[str, Any]:
    rep = {"mode": mode, "metrics": {}, "cases": [{"id": "a", "seconds": 40.0}], "timing": None}
    return {"schema": 1, "modes": {mode: live.baseline_entry(rep)}}


async def test_compare_reports_speed_gates_and_fails_on_a_broken_variant() -> None:
    gates = {"speed": SPEED}
    good = live.compare_to_baseline(await run(Double()), frozen_before("coverage"), gates)
    assert good["regressions"] == []
    assert any(x.startswith("GATE  speed_coverage_seconds_p50") for x in good["lines"])
    for double, gate in [
        (Double(load_ms=12_000), "speed_load_ms_total"),
        (Double(truncated="prompt"), "speed_prompt_truncated_count"),
        (Double(truncated="output"), "speed_output_truncated_count"),
        (Double(timeout=True), "speed_over_budget_count"),
    ]:
        res = live.compare_to_baseline(await run(double), frozen_before("coverage"), gates)
        assert [r for r in res["regressions"] if gate in r], gate
    slow = live.compare_to_baseline(
        await run(Double(), seconds=31.0), frozen_before("coverage"), gates
    )
    assert [r for r in slow["regressions"] if "speed_coverage_seconds_p50" in r]


async def test_compare_with_the_shipped_gates_catches_truncation_once() -> None:
    res = live.compare_to_baseline(
        await run(Double(truncated="prompt")), frozen_before("coverage"), load_gates()
    )
    assert len([r for r in res["regressions"] if "truncated" in r]) == 1


async def test_compare_cli_exits_1_on_a_speed_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rep = await run(Double(load_ms=12_000))
    rep["metrics"] = {}
    saved, base = tmp_path / "r.json", tmp_path / "b.json"
    saved.write_text(json.dumps(rep), encoding="utf-8")
    base.write_text(json.dumps(frozen_before("coverage")), encoding="utf-8")
    code = live.main(["coverage", "--rescore", str(saved), "--compare", str(base)])
    assert code == 1
    assert "speed_load_ms_total" in capsys.readouterr().out
