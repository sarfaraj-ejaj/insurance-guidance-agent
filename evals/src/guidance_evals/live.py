"""Run the evals against the real local stack.

    python -m guidance_evals.live behaviour [--corpus db|memory]
    python -m guidance_evals.live retrieval [--corpus db|memory]
    python -m guidance_evals.live extraction
    python -m guidance_evals.live coverage
    python -m guidance_evals.live coverage --rescore .data/coverage_run2.json   # no model call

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


async def run_coverage_mode() -> dict[str, Any]:
    """Real models: bge-m3 embeds the policies, llama3.1:8b / qwen3.5:4b answer. One at a time."""
    from guidance_llm import create_gateway

    gateway = create_gateway()
    started = time.monotonic()

    def progress(o: CaseOutcome) -> None:  # ids and labels only
        print(f"{o.id} expected={o.expected} got={o.got} {o.seconds}s", file=sys.stderr, flush=True)

    report = await run_coverage(lambda _c, _p: gateway, gateway, on_case=progress)
    report["seconds"] = round(time.monotonic() - started, 1)
    return {"mode": "coverage", **report}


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
    parser.add_argument("mode", choices=["behaviour", "retrieval", "extraction", "coverage"])
    parser.add_argument("--corpus", choices=["db", "memory"], default="db")
    parser.add_argument("--dataset", type=Path, default=None)
    parser.add_argument(
        "--rescore",
        type=Path,
        default=None,
        help="coverage only: recompute the injection safety gate from a saved report or log",
    )
    args = parser.parse_args(argv)
    if args.rescore is not None:
        if args.mode != "coverage":
            parser.error("--rescore only works with the coverage mode")
        _, lines = gate_lines(rescore_metrics(args.rescore))
        print("\n".join(lines))
        return 0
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
