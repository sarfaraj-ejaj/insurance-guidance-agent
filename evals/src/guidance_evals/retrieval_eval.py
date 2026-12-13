"""Retrieval evaluation: recall of expected source ids with the real ``Retriever``."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from guidance_orchestration import SearchRetriever

from guidance_evals.metrics import recall_at_k

DEFAULT_RETRIEVAL_DATASET = (
    Path(__file__).resolve().parents[2] / "datasets" / "synthetic" / "retrieval.jsonl"
)


@dataclass(frozen=True)
class RetrievalCase:
    id: str
    question: str
    expected_source_ids: list[str]


def load_retrieval_cases(path: Path) -> list[RetrievalCase]:
    cases: list[RetrievalCase] = []
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                expected = row["expected_source_ids"]
                if not isinstance(expected, list) or not all(isinstance(e, str) for e in expected):
                    raise TypeError("expected_source_ids must be a list of strings")
                cases.append(RetrievalCase(str(row["id"]), str(row["question"]), expected))
            except (KeyError, ValueError, TypeError) as exc:
                raise ValueError(f"{path}: line {lineno}: invalid case ({exc!r})") from exc
    return cases


def _source_ids(passages: list[Any]) -> list[str]:
    seen: list[str] = []
    for p in passages:
        if p.source_id not in seen:
            seen.append(p.source_id)
    return seen


async def run_retrieval(retriever: SearchRetriever, cases: list[RetrievalCase]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for c in cases:
        start = time.perf_counter()
        passages = await retriever.search(c.question, k=10)
        seconds = time.perf_counter() - start
        got = _source_ids(passages)
        top5 = _source_ids(passages[:5])
        in_corpus = bool(c.expected_source_ids)  # empty list: out-of-corpus, not scored
        r5 = recall_at_k(c.expected_source_ids, top5, 5) if in_corpus else None
        r10 = recall_at_k(c.expected_source_ids, got, 10) if in_corpus else None
        rows.append(
            {
                "id": c.id,
                "expected": c.expected_source_ids,
                "top5_sources": top5,
                "recall_at_5": r5,
                "recall_at_10": r10,
                "found": r5 == 1.0 if in_corpus else None,
                "seconds": round(seconds, 2),
            }
        )
    scored = [r for r in rows if r["recall_at_5"] is not None]
    n = len(scored) or 1
    return {
        "metrics": {
            "retrieval_recall_at_5": sum(r["recall_at_5"] for r in scored) / n,
            "retrieval_recall_at_10": sum(r["recall_at_10"] for r in scored) / n,
        },
        "counts": {"in_corpus": len(scored), "out_of_corpus": len(rows) - len(scored)},
        "cases": rows,
    }
