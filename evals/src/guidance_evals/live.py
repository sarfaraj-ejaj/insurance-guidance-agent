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


CLAIMS_REPORT = Path(__file__).resolve().parents[3] / ".data" / "claims_run.json"


async def run_claims_mode(
    seeds: Sequence[int], claim_types: Sequence[ClaimType], out: Path
) -> dict[str, Any]:
    """Real models: bge-m3 embeds the fake policies, llama3.1:8b extracts. One call at a time."""
    from guidance_llm import create_gateway

    gateway = create_gateway()
    cases = claims_eval.build_cases(seeds=seeds, claim_types=claim_types)
    print(f"{len(cases)} cases, up to {3 * len(cases)} model calls", file=sys.stderr, flush=True)
    started = time.monotonic()
    done: list[dict[str, Any]] = []
    out.parent.mkdir(parents=True, exist_ok=True)

    def progress(row: dict[str, Any]) -> None:  # ids, counts and item codes only
        done.append(row)
        partial = {"mode": "claims", "complete": False, **claims_eval.aggregate(done)}
        out.write_text(json.dumps({**partial, "cases": done}, indent=2), encoding="utf-8")
        status = row.get("error") or f"failures={len(row['failures'])}"
        print(
            f"{len(done)}/{len(cases)} {row['id']} {row['seconds']}s {status}",
            file=sys.stderr,
            flush=True,
        )

    report = await claims_eval.run_claims(lambda _c, _p: gateway, cases, on_case=progress)
    report["seconds"] = round(time.monotonic() - started, 1)
    return {"mode": "claims", "complete": True, **report}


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
    args = parser.parse_args(argv)
    if args.mode not in ("claims", "scans") and (args.seeds or args.out):
        parser.error("--seeds and --out only work with the claims and scans modes")
    if args.mode != "claims" and args.types:
        parser.error("--types only works with the claims mode")
    if args.mode != "scans" and args.variants:
        parser.error("--variants only works with the scans mode")
    if args.rescore is not None:
        if args.mode not in ("coverage", "claims", "scans"):
            parser.error("--rescore only works with the coverage, claims and scans modes")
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
        return 0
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
