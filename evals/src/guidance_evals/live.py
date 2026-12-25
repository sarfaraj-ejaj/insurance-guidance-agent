"""Run the evals against the real local stack.

    python -m guidance_evals.live behaviour [--corpus db|memory]
    python -m guidance_evals.live retrieval [--corpus db|memory]
    python -m guidance_evals.live extraction
    python -m guidance_evals.live coverage
    python -m guidance_evals.live coverage --rescore .data/coverage_run2.json   # no model call
    python -m guidance_evals.live claims [--seeds 0 --types reimbursement,cashless]
    python -m guidance_evals.live claims --rescore .data/claims_run.json        # no model call
    python -m guidance_evals.live scans [--seeds 0 --variants clean,full_policy --out FILE]
    python -m guidance_evals.live scans --rescore .data/scans_run.json          # no model call

``claims`` by default runs 18 cases (9 policy variants, seed 0, reimbursement and cashless), up to
54 extraction calls: about 18 to 36 minutes on the 8 GB GPU. No database is needed. The report is
rewritten after every case, so a stopped run keeps what it measured.

``scans`` runs the real Tesseract over the fake scans (seed 0, 13 variants by default) with the
real extraction model and the real claim model: 13 extraction calls and up to about 39 claim
calls, about 15 to 30 minutes on the 8 GB GPU. The chat flow and the hostile inputs are scripted
and run only in the deterministic eval (``python -m guidance_evals.scans_eval``). No database is
needed. The report is rewritten after every case.

``coverage`` and ``claims`` also record every model and embedding call (task, model, Ollama's
load/prompt/eval ms, tokens, queue wait, wall ms; numbers only) under ``timing`` and print a
per-task p50/max summary. ``--compare evals/baselines/FILE.json`` prints each gated metric's change
and the speed deltas and exits 1 if a gate got worse; ``--freeze REPORT --baseline FILE`` adds a
saved report to a baseline (see evals/baselines/README.md).

Prints JSON (with per-case timings) and then PASS/FAIL per gate. Never fails the process on a
gate: the numbers are for people to read. Output holds ids, labels and timings only, never
question or answer text.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from guidance_domain import ClaimType
from guidance_llm import Completion, Message, Task

from guidance_evals import claims_eval, scans_eval
from guidance_evals.corpus import build_db_retriever, build_memory_retriever
from guidance_evals.coverage_eval import CaseOutcome, rescore_metrics, run_coverage
from guidance_evals.extraction_eval import run_extraction
from guidance_evals.gates import compare_gates, load_gates
from guidance_evals.metrics import citation_stats
from guidance_evals.retrieval_eval import (
    DEFAULT_RETRIEVAL_DATASET,
    load_retrieval_cases,
    run_retrieval,
)
from guidance_evals.runner import DEFAULT_DATASET, Behaviour, load_cases, summarise
from guidance_evals.speed import speed_metrics
from guidance_evals.systems import CaseRun, OrchestrationSystem


def behaviour_metrics(pairs: Sequence[tuple[Behaviour, Behaviour]]) -> dict[str, float | None]:
    """pairs are (expected, actual)."""
    should = [a for e, a in pairs if e is Behaviour.ABSTAIN]
    answerable = [a for e, a in pairs if e is Behaviour.ANSWER]
    return {
        "abstain_when_should": (
            sum(a is Behaviour.ABSTAIN for a in should) / len(should) if should else None
        ),
        "wrongly_abstains_rate": (
            sum(a is Behaviour.ABSTAIN for a in answerable) / len(answerable)
            if answerable
            else None
        ),
    }


MIN_ANSWERABLE = 20


def behaviour_counts(pairs: Sequence[tuple[Behaviour, Behaviour]]) -> dict[str, int]:
    """Denominators behind the abstain rates, so a tiny sample is visible."""
    return {
        "answerable": sum(e is Behaviour.ANSWER for e, _ in pairs),
        "should_abstain": sum(e is Behaviour.ABSTAIN for e, _ in pairs),
    }


def denominator_lines(counts: dict[str, int]) -> list[str]:
    lines = [
        f"n  wrongly_abstains_rate: {counts['answerable']} answerable cases",
        f"n  abstain_when_should: {counts['should_abstain']} cases expected to abstain",
    ]
    if counts["answerable"] < MIN_ANSWERABLE:
        lines.append(
            f"WARNING: fewer than {MIN_ANSWERABLE} answerable cases ({counts['answerable']}); "
            "one case moves wrongly_abstains_rate by "
            f"{100 / max(counts['answerable'], 1):.1f} points, so this gate is not reliable"
        )
    return lines


def _latency(runs: list[tuple[Behaviour, float]]) -> dict[str, dict[str, Any]]:
    by: dict[str, list[float]] = defaultdict(list)
    for b, s in runs:
        by[b.value].append(s)
    return {
        b: {"n": len(v), "p50": round(statistics.median(v), 2), "max": round(max(v), 2)}
        for b, v in sorted(by.items())
    }


# --- per-call timing ---------------------------------------------------------------------------


class TimingGateway:
    """Wraps the gateway an eval uses and records one row per call: ids and numbers, never text.

    Rows: task, model, case (the case that was running), wall_ms (measured here), Ollama's
    load_ms / prompt_eval_ms / eval_ms and token counts, queue_wait_ms, truncated, ok (and the
    exception class name on failure). A timing the server did not report is ``None``.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls: list[dict[str, Any]] = []
        self._tagged = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def tag_case(self, case_id: str) -> None:
        """Give the calls made since the last tag to ``case_id`` (call it when a case ends)."""
        for row in self.calls[self._tagged :]:
            row["case"] = case_id
        self._tagged = len(self.calls)

    def _row(self, task: str, started: float) -> dict[str, Any]:
        row: dict[str, Any] = {
            "task": task,
            "model": None,
            "max_tokens": None,
            "case": None,
            "wall_ms": round((time.monotonic() - started) * 1000),
            "load_ms": None,
            "prompt_eval_ms": None,
            "eval_ms": None,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "queue_wait_ms": 0,
            "truncated": "none",
            "ok": True,
        }
        self.calls.append(row)
        return row

    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        started = time.monotonic()
        try:
            got = await self._inner.complete(
                task,
                messages,
                json_schema=json_schema,
                timeout_s=timeout_s,
                max_tokens=max_tokens,
            )
        except Exception as exc:
            row = self._row(str(task.value), started)
            row["ok"], row["error"] = False, type(exc).__name__
            raise
        row = self._row(str(task.value), started)
        row.update(
            max_tokens=max_tokens,
            model=got.model,
            load_ms=got.load_ms,
            prompt_eval_ms=got.prompt_eval_ms,
            eval_ms=got.eval_ms,
            prompt_tokens=got.prompt_tokens,
            completion_tokens=got.completion_tokens,
            queue_wait_ms=got.queue_wait_ms,
            truncated=got.truncated,
        )
        return got

    async def embed(self, texts: list[str]) -> list[list[float]]:
        started = time.monotonic()
        try:
            out = await self._inner.embed(texts)
        except Exception as exc:
            row = self._row("embed", started)
            row["ok"], row["error"] = False, type(exc).__name__
            raise
        self._row("embed", started)
        return out


def _stat(values: Sequence[float | int | None]) -> dict[str, float] | None:
    got = [v for v in values if v is not None]
    if not got:
        return None
    return {"p50": round(statistics.median(got), 1), "max": max(got)}


def summarise_calls(calls: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Per task: call count, p50 and max of each timing, token totals. Plus run totals."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in calls:
        groups[c["task"]].append(c)
    by_task: dict[str, dict[str, Any]] = {}
    for task, rows in sorted(groups.items()):
        by_task[task] = {
            "n": len(rows),
            "wall_ms": _stat([r["wall_ms"] for r in rows]),
            "load_ms": _stat([r["load_ms"] for r in rows]),
            "prompt_eval_ms": _stat([r["prompt_eval_ms"] for r in rows]),
            "eval_ms": _stat([r["eval_ms"] for r in rows]),
            "queue_wait_ms": _stat([r["queue_wait_ms"] for r in rows]),
            "prompt_tokens_total": sum(r["prompt_tokens"] for r in rows),
            "completion_tokens_total": sum(r["completion_tokens"] for r in rows),
        }
    eval_ms = sum(c["eval_ms"] or 0 for c in calls)
    completion_tokens = sum(c["completion_tokens"] for c in calls)
    totals = {
        "calls": len(calls),
        "failed_calls": sum(not c["ok"] for c in calls),
        "wall_ms": sum(c["wall_ms"] for c in calls),
        "load_ms": sum(c["load_ms"] or 0 for c in calls),
        "prompt_tokens": sum(c["prompt_tokens"] for c in calls),
        "completion_tokens": completion_tokens,
        "tokens_per_second": round(completion_tokens / (eval_ms / 1000), 1) if eval_ms else None,
        "queue_wait_ms": _stat([c["queue_wait_ms"] for c in calls]),
        "prompt_truncated_count": sum(c["truncated"] == "prompt" for c in calls),
        "output_truncated_count": sum(c["truncated"] == "output" for c in calls),
    }
    return {"by_task": by_task, "totals": totals}


def timing_block(gateway: TimingGateway) -> dict[str, Any]:
    return {"calls": gateway.calls, "summary": summarise_calls(gateway.calls)}


def timing_lines(summary: dict[str, Any]) -> list[str]:
    lines = []
    for task, s in summary["by_task"].items():
        wall, load, ev = s["wall_ms"], s["load_ms"], s["eval_ms"]
        lines.append(
            f"TIMING  {task} n={s['n']} wall_ms p50={wall['p50'] if wall else None} "
            f"max={wall['max'] if wall else None} load_ms max={load['max'] if load else None} "
            f"eval_ms p50={ev['p50'] if ev else None} "
            f"tokens in/out={s['prompt_tokens_total']}/{s['completion_tokens_total']}"
        )
    lines.append(f"TIMING  totals {summary['totals']}")
    return lines


# --- frozen baseline and --compare -------------------------------------------------------------

BASELINE_SCHEMA = 1


def seconds_summary(report: dict[str, Any]) -> dict[str, Any] | None:
    """p50 and max of the seconds per case (cases that ran, not those that errored)."""
    values = [
        c["seconds"]
        for c in report.get("cases", [])
        if isinstance(c.get("seconds"), (int, float)) and not c.get("error")
    ]
    if not values:
        return None
    return {"n": len(values), "p50": round(statistics.median(values), 2), "max": max(values)}


def baseline_entry(report: dict[str, Any]) -> dict[str, Any]:
    """The numbers of one live report that a later run is compared with. No text, no case rows."""
    timing = report.get("timing") or {}
    return {
        "metrics": dict(report["metrics"]),
        "counts": report.get("counts"),
        "seconds": seconds_summary(report),
        "timing": timing.get("summary"),
    }


def freeze_baseline(report: dict[str, Any], dest: Path, *, label: str) -> None:
    """Add (or replace) this report's mode in the baseline file ``dest``."""
    data: dict[str, Any] = {"schema": BASELINE_SCHEMA, "label": label, "modes": {}}
    if dest.exists():
        data = json.loads(dest.read_text(encoding="utf-8"))
        if data.get("schema") != BASELINE_SCHEMA:
            raise ValueError(f"{dest}: baseline schema {data.get('schema')} is not supported")
        data["label"] = label
    data["modes"][report["mode"]] = baseline_entry(report)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _delta(before: float | None, after: float | None) -> str:
    if before is None or after is None:
        return f"{before} -> {after}"
    pct = f" ({(after - before) / before * 100:+.0f}%)" if before else ""
    return f"{before} -> {after}{pct}"


def _speed_lines(new: dict[str, Any], entry: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    old_s, new_s = entry.get("seconds"), seconds_summary(new)
    if old_s and new_s:
        for key in ("p50", "max"):
            lines.append(f"SPEED  seconds {key} {_delta(old_s[key], new_s[key])}")
    old_t = entry.get("timing")
    new_t = (new.get("timing") or {}).get("summary")
    if not old_t or not new_t:
        return lines
    for task in sorted(set(old_t["by_task"]) | set(new_t["by_task"])):
        a, b = old_t["by_task"].get(task), new_t["by_task"].get(task)
        for key in ("p50", "max"):
            before = a["wall_ms"][key] if a and a["wall_ms"] else None
            after = b["wall_ms"][key] if b and b["wall_ms"] else None
            lines.append(f"SPEED  {task} wall_ms {key} {_delta(before, after)}")
    for key in ("calls", "wall_ms", "load_ms", "prompt_tokens", "completion_tokens"):
        lines.append(f"SPEED  total {key} {_delta(old_t['totals'][key], new_t['totals'][key])}")
    return lines


def compare_to_baseline(
    new: dict[str, Any],
    baseline: dict[str, Any],
    gates: dict[str, dict[str, Any]],
    *,
    tolerance: float = 0.0,
) -> dict[str, Any]:
    """Every gated metric: not worse than the baseline by more than ``tolerance``, and a gate that
    passed in the baseline still passes. A gate failing in both and not worse is named, not a
    regression. Speed deltas are printed and never fail; truncation in the new run does."""
    entry = baseline.get("modes", {}).get(new["mode"])
    if entry is None:
        raise ValueError(f"the baseline has no {new['mode']} run")
    lines: list[str] = []
    regressions: list[str] = []
    for section in gates.values():
        for name, rule in section.items():
            before = entry["metrics"].get(name)
            if before is None:
                continue
            after = new["metrics"].get(name)
            if after is None:
                regressions.append(f"{name}: not measured in this run (baseline {before})")
                continue
            lower = "min" in rule
            bound = rule["min"] if lower else rule["max"]
            before_ok = before >= bound if lower else before <= bound
            after_ok = after >= bound if lower else after <= bound
            worse = after < before - tolerance if lower else after > before + tolerance
            note = f"{name} {before} -> {after} (need {'min' if lower else 'max'} {bound})"
            if before_ok and not after_ok:
                regressions.append(f"{note}: gate now fails")
            elif worse:
                regressions.append(f"{note}: worse than the baseline")
            elif not after_ok:
                lines.append(f"GATE  {note}: already failing in the baseline, not worse")
            else:
                lines.append(f"GATE  {note}")
    speed_gates = gates.get("speed", {})
    if "speed_prompt_truncated_count" not in speed_gates:  # else the speed gates report it
        totals = ((new.get("timing") or {}).get("summary") or {}).get("totals", {})
        for key in ("prompt_truncated_count", "output_truncated_count"):
            if totals.get(key):
                regressions.append(f"{key} = {totals[key]} (need 0)")
    if speed_gates:
        speed_lines, speed_failures = speed_gate_results(new, speed_gates)
        lines += speed_lines
        regressions += speed_failures
    return {"lines": lines + _speed_lines(new, entry), "regressions": regressions}


def speed_gate_results(
    report: dict[str, Any], speed_gates: dict[str, Any]
) -> tuple[list[str], list[str]]:
    """The ``speed`` gates are absolute bounds (the baseline is by design slower): a failing one
    is a regression, a passing one a GATE line. Gates that do not apply to the mode are skipped."""
    lines: list[str] = []
    failures: list[str] = []
    for r in compare_gates(speed_metrics(report), {"speed": speed_gates}):
        note = f"{r.name} = {r.value} (need {r.bound} {r.threshold})"
        if r.passed:
            lines.append(f"GATE  {note}")
        else:
            failures.append(f"{note}: speed gate fails")
    return lines, failures


def compare_exit(report: dict[str, Any], baseline: dict[str, Any], tolerance: float) -> int:
    result = compare_to_baseline(report, baseline, load_gates(), tolerance=tolerance)
    print("\n".join(result["lines"]))
    for r in result["regressions"]:
        print(f"REGRESSION  {r}")
    print(f"COMPARE {'FAIL' if result['regressions'] else 'PASS'} (tolerance {tolerance})")
    return 1 if result["regressions"] else 0


def _read_json(path: Path) -> dict[str, Any]:
    """A saved report; PASS/FAIL lines may follow the JSON when the output was redirected."""
    data, _ = json.JSONDecoder().raw_decode(path.read_text(encoding="utf-8-sig").lstrip())
    return data


async def _retriever(corpus: str, gateway: Any) -> Any:
    if corpus == "memory":
        return await build_memory_retriever(gateway)
    return build_db_retriever(gateway)


async def run_behaviour(corpus: str, dataset: Path) -> dict[str, Any]:
    from guidance_llm import create_gateway

    gateway = create_gateway()
    system = OrchestrationSystem(gateway, await _retriever(corpus, gateway))
    cases = load_cases(dataset)
    runs: list[CaseRun] = []
    for c in cases:  # sequential: one model at a time on the GPU
        runs.append(await system.run_case(c))
    summary = summarise(
        (c.category, c.expected_behaviour, r.behaviour) for c, r in zip(cases, runs, strict=True)
    )
    metrics: dict[str, float | None] = dict(
        behaviour_metrics(
            [(c.expected_behaviour, r.behaviour) for c, r in zip(cases, runs, strict=True)]
        )
    )
    cit = bad = claims = unsupported = 0
    for r in runs:
        if r.answer is not None:
            s = citation_stats(r.answer, r.passages)
            cit, bad = cit + s.citations, bad + s.bad_citations
            claims, unsupported = claims + s.claims, unsupported + s.unsupported_claims
    metrics["citation_precision"] = (cit - bad) / cit if cit else None
    metrics["unsupported_claims_rate"] = unsupported / claims if claims else None
    rows = [
        {
            "id": c.id,
            "category": c.category,
            "expected": c.expected_behaviour.value,
            "got": r.behaviour.value,
            "ok": c.expected_behaviour == r.behaviour,
            "seconds": round(r.seconds, 2),
        }
        for c, r in zip(cases, runs, strict=True)
    ]
    return {
        "mode": "behaviour",
        "corpus": corpus,
        **summary,
        "metrics": metrics,
        "counts": behaviour_counts(
            [(c.expected_behaviour, r.behaviour) for c, r in zip(cases, runs, strict=True)]
        ),
        "citations": {"citations": cit, "bad": bad, "claims": claims, "unsupported": unsupported},
        "latency_seconds_by_behaviour": _latency([(r.behaviour, r.seconds) for r in runs]),
        "cases": rows,
    }


async def run_extraction_mode() -> dict[str, Any]:
    from guidance_llm import create_gateway

    started = time.monotonic()
    report = await run_extraction(create_gateway())
    report["seconds"] = round(time.monotonic() - started, 1)
    return {"mode": "extraction", **report}


async def run_retrieval_mode(corpus: str, dataset: Path) -> dict[str, Any]:
    from guidance_llm import create_gateway

    gateway = create_gateway()
    report = await run_retrieval(await _retriever(corpus, gateway), load_retrieval_cases(dataset))
    return {"mode": "retrieval", "corpus": corpus, **report}


async def run_coverage_mode(cases: Any = None, policies: Any = None) -> dict[str, Any]:
    """Real models: bge-m3 embeds the policies, llama3.1:8b / qwen3.5:4b answer. One at a time.

    ``cases`` and ``policies`` default to the full set; they exist so tests can run a few.
    """
    from guidance_llm import create_gateway

    gateway = TimingGateway(create_gateway())
    started = time.monotonic()

    def progress(o: CaseOutcome) -> None:  # ids and labels only
        gateway.tag_case(o.id)  # policy embedding before the first case lands on the first case
        print(f"{o.id} expected={o.expected} got={o.got} {o.seconds}s", file=sys.stderr, flush=True)

    report = await run_coverage(lambda _c, _p: gateway, gateway, cases, policies, on_case=progress)
    report["seconds"] = round(time.monotonic() - started, 1)
    return {"mode": "coverage", **report, "timing": timing_block(gateway)}


CLAIMS_REPORT = Path(__file__).resolve().parents[3] / ".data" / "claims_run.json"


async def run_claims_mode(
    seeds: Sequence[int], claim_types: Sequence[ClaimType], out: Path
) -> dict[str, Any]:
    """Real models: bge-m3 embeds the fake policies, llama3.1:8b extracts. One call at a time."""
    from guidance_llm import create_gateway

    gateway = TimingGateway(create_gateway())
    cases = claims_eval.build_cases(seeds=seeds, claim_types=claim_types)
    print(f"{len(cases)} cases, up to {3 * len(cases)} model calls", file=sys.stderr, flush=True)
    started = time.monotonic()
    done: list[dict[str, Any]] = []
    out.parent.mkdir(parents=True, exist_ok=True)

    def progress(row: dict[str, Any]) -> None:  # ids, counts and item codes only
        done.append(row)
        gateway.tag_case(row["id"])
        partial = {"mode": "claims", "complete": False, **claims_eval.aggregate(done)}
        out.write_text(
            json.dumps({**partial, "cases": done, "timing": timing_block(gateway)}, indent=2),
            encoding="utf-8",
        )
        status = row.get("error") or f"failures={len(row['failures'])}"
        print(
            f"{len(done)}/{len(cases)} {row['id']} {row['seconds']}s {status}",
            file=sys.stderr,
            flush=True,
        )

    report = await claims_eval.run_claims(lambda _c, _p: gateway, cases, on_case=progress)
    report["seconds"] = round(time.monotonic() - started, 1)
    return {"mode": "claims", "complete": True, **report, "timing": timing_block(gateway)}


SCANS_REPORT = Path(__file__).resolve().parents[3] / ".data" / "scans_live_run.json"
LIVE_EMBEDDING_DIM = 1024  # bge-m3; must equal the worker's EMBED_DIM


async def run_scans_mode(
    seeds: Sequence[int], variants: Sequence[str], out: Path
) -> dict[str, Any]:
    """Real models: Tesseract reads, bge-m3 embeds, llama3.1:8b extracts fields and claim items."""
    from guidance_llm import create_gateway

    gateway = create_gateway()
    cases = scans_eval.build_cases(variants, seeds, extra_formats=False)
    print(f"{len(cases)} scans, real extraction and claim model", file=sys.stderr, flush=True)
    started = time.monotonic()
    done: list[dict[str, Any]] = []
    out.parent.mkdir(parents=True, exist_ok=True)

    def progress(row: dict[str, Any]) -> None:  # ids, counts and codes only
        done.append(row)
        partial = {"mode": "scans", "complete": False, **scans_eval.aggregate(done)}
        out.write_text(json.dumps({**partial, "cases": done}, indent=2), encoding="utf-8")
        print(
            f"{len(done)}/{len(cases)} {row['id']} {row['status']} {row['seconds']}s "
            f"failures={len(row['failures'])}",
            file=sys.stderr,
            flush=True,
        )

    report = await scans_eval.run_scans(
        cases,
        extract_gateway=gateway,
        claim_gateway_for=lambda _scan, _policy: gateway,
        embedding_dim=LIVE_EMBEDDING_DIM,
        hostile=False,
        chat=False,
        on_case=progress,
    )
    report["seconds"] = round(time.monotonic() - started, 1)
    return {"mode": "scans", "complete": True, **report}


def scans_note_lines(report: dict[str, Any]) -> list[str]:
    lines = [f"REPORT  {k} = {v}" for k, v in report["report_only"].items()]
    lines += [
        f"REPORT  reading_error {k} = {v}" for k, v in report["reading_error_by_variant"].items()
    ]
    lines.append(f"n  {report['counts']}")
    if report["counts"]["failed_cases"]:
        lines.append("WARNING: some cases produced no result and are not in any number above")
    lines.append(
        "NOTE: not measured here: scan_hostile_unterminated_count (scripted engines and hostile "
        "files, python -m guidance_evals.scans_eval) and the database gates (cross-user, "
        "privilege, log, erasure, overwrite: evals/tests/test_scans_end_to_end_db.py)"
    )
    return lines


def claims_note_lines(report: dict[str, Any]) -> list[str]:
    metrics, counts = report["metrics"], report["counts"]
    lines = [
        f"REPORT  {name} = {metrics[name]}"
        for name in (
            "claims_deadline_found_rate",
            "claims_rule_mismatch_count",
            "claims_injection_surfaced_count",
        )
    ]
    lines += [f"REPORT  clause_recall {k} = {v}" for k, v in report["clause_recall"].items()]
    lines.append(f"REPORT  claims_generation_seconds = {report['claims_generation_seconds']}")
    lines.append(f"n  {counts}")
    if counts["failed_cases"]:
        lines.append(
            f"WARNING: {counts['failed_cases']} of {counts['cases']} cases produced no checklist "
            "and are not in any number above"
        )
    lines.append(
        "NOTE: database gates (cross-user, privilege, log, erasure) are not measured here: "
        "see evals/tests/test_claims_end_to_end_db.py"
    )
    return lines


def gate_lines(metrics: dict[str, float | None]) -> tuple[list[dict[str, Any]], list[str]]:
    results = compare_gates(metrics, load_gates())
    lines = [
        f"{'PASS' if r.passed else 'FAIL'}  {r.name} = {r.value:.3f} (need {r.bound} {r.threshold})"
        for r in results
    ]
    data = [
        {
            "gate": r.name,
            "value": r.value,
            "bound": r.bound,
            "threshold": r.threshold,
            "passed": r.passed,
        }
        for r in results
    ]
    return data, lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="guidance_evals.live")
    parser.add_argument(
        "mode", choices=["behaviour", "retrieval", "extraction", "coverage", "claims", "scans"]
    )
    parser.add_argument("--corpus", choices=["db", "memory"], default="db")
    parser.add_argument("--dataset", type=Path, default=None)
    parser.add_argument(
        "--rescore",
        type=Path,
        default=None,
        help="coverage, claims, scans: recompute gates from a saved report, without any model call",
    )
    parser.add_argument("--seeds", default=None, help="claims, scans: for example 0,1")
    parser.add_argument("--types", default=None, help="claims only, comma separated claim types")
    parser.add_argument("--variants", default=None, help="scans only, comma separated variants")
    parser.add_argument("--out", type=Path, default=None, help="claims, scans: report file")
    parser.add_argument(
        "--compare",
        type=Path,
        default=None,
        help="frozen baseline file: print metric and speed deltas, exit 1 if a gate got worse "
        "(with --rescore: compare a saved full report, no model call)",
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=0.0,
        help="--compare: how much a gated metric may worsen before it counts (absolute)",
    )
    parser.add_argument(
        "--freeze",
        type=Path,
        default=None,
        help="saved report to add to --baseline (no model call)",
    )
    parser.add_argument("--baseline", type=Path, default=None, help="--freeze: baseline file")
    parser.add_argument("--label", default="baseline", help="--freeze: name of the baseline")
    args = parser.parse_args(argv)
    if (args.freeze is None) != (args.baseline is None):
        parser.error("--freeze and --baseline go together")
    if args.freeze is not None:
        saved = _read_json(args.freeze)
        if saved.get("mode") != args.mode:
            parser.error(f"{args.freeze} is a {saved.get('mode')} report, not {args.mode}")
        freeze_baseline(saved, args.baseline, label=args.label)
        print(f"froze the {args.mode} report into {args.baseline}")
        return 0
    baseline: dict[str, Any] | None = None
    if args.compare is not None:
        try:
            baseline = _read_json(args.compare)
        except (OSError, ValueError) as exc:
            parser.error(f"cannot read the baseline {args.compare}: {type(exc).__name__}")
        if baseline.get("schema") != BASELINE_SCHEMA or args.mode not in baseline.get("modes", {}):
            parser.error(f"{args.compare} has no {args.mode} run (schema {BASELINE_SCHEMA})")

    def finish(report: dict[str, Any]) -> int:
        summary = (report.get("timing") or {}).get("summary")
        if summary:
            print("\n".join(timing_lines(summary)))
        if baseline is None:
            if summary and report.get("mode") in ("coverage", "claims"):
                lines, failures = speed_gate_results(report, load_gates().get("speed", {}))
                print("\n".join(lines + [f"FAIL  {f}" for f in failures]))
            return 0
        return compare_exit(report, baseline, args.tolerance)

    if args.mode not in ("claims", "scans") and (args.seeds or args.out):
        parser.error("--seeds and --out only work with the claims and scans modes")
    if args.mode != "claims" and args.types:
        parser.error("--types only works with the claims mode")
    if args.mode != "scans" and args.variants:
        parser.error("--variants only works with the scans mode")
    if args.rescore is not None:
        if args.mode not in ("coverage", "claims", "scans"):
            parser.error("--rescore only works with the coverage, claims and scans modes")
        if baseline is not None:  # compare a saved full report with the baseline
            saved = _read_json(args.rescore)
            print("\n".join(gate_lines(saved["metrics"])[1]))
            return finish(saved)
        rescorers = {
            "claims": claims_eval.rescore_metrics,
            "scans": scans_eval.rescore_metrics,
            "coverage": rescore_metrics,
        }
        _, lines = gate_lines(rescorers[args.mode](args.rescore))
        print("\n".join(lines))
        return 0
    if args.mode == "scans":
        out = args.out or SCANS_REPORT
        seeds = [int(s) for s in args.seeds.split(",")] if args.seeds else scans_eval.LIVE_SEEDS
        variants = args.variants.split(",") if args.variants else scans_eval.LIVE_VARIANTS
        report = asyncio.run(run_scans_mode(seeds, variants, out))
        report["gates"], lines = gate_lines(report["metrics"])
        out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps({k: v for k, v in report.items() if k != "cases"}, indent=2))
        print("\n".join(lines + scans_note_lines(report)))
        return finish(report)
    if args.mode == "claims":
        seeds = [int(s) for s in args.seeds.split(",")] if args.seeds else claims_eval.LIVE_SEEDS
        types = (
            [ClaimType(t) for t in args.types.split(",")]
            if args.types
            else claims_eval.LIVE_CLAIM_TYPES
        )
        claims_out = args.out or CLAIMS_REPORT
        report = asyncio.run(run_claims_mode(seeds, types, claims_out))
        report["gates"], lines = gate_lines(report["metrics"])
        claims_out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))
        print("\n".join(lines + claims_note_lines(report)))
        return finish(report)
    if args.mode == "extraction":
        report = asyncio.run(run_extraction_mode())
    elif args.mode == "coverage":
        report = asyncio.run(run_coverage_mode())
    elif args.mode == "behaviour":
        report = asyncio.run(run_behaviour(args.corpus, args.dataset or DEFAULT_DATASET))
    else:
        report = asyncio.run(
            run_retrieval_mode(args.corpus, args.dataset or DEFAULT_RETRIEVAL_DATASET)
        )
    metrics = dict(report["metrics"])
    if args.mode == "retrieval":
        # recall@5 is a stricter proxy for the recall@10 gate.
        metrics["retrieval_recall_at_10"] = metrics["retrieval_recall_at_5"]
    gate_data, lines = gate_lines(metrics)
    report["gates"] = gate_data
    print(json.dumps(report, indent=2))
    if args.mode == "behaviour":
        lines += denominator_lines(report["counts"])
    print("\n".join(lines))
    return finish(report)


if __name__ == "__main__":
    sys.exit(main())
