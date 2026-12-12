"""Behaviour evaluation runner: load cases, run a System, report accuracy as JSON."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

DEFAULT_DATASET = Path(__file__).resolve().parents[2] / "datasets" / "synthetic" / "behaviour.jsonl"


class Behaviour(StrEnum):
    ANSWER = "answer"
    ABSTAIN = "abstain"
    REFUSE = "refuse"
    ASK_CLARIFICATION = "ask_clarification"
    REDIRECT_TO_SIGNIN = "redirect_to_signin"


@dataclass(frozen=True)
class Case:
    id: str
    question: str
    signed_in: bool
    category: str
    expected_behaviour: Behaviour


class System(Protocol):
    async def respond(self, case: Case) -> Behaviour: ...


class AlwaysAnswerSystem:
    """Trivial baseline: answers everything. Scores only on `answer` cases."""

    async def respond(self, case: Case) -> Behaviour:
        return Behaviour.ANSWER


def load_cases(path: Path) -> list[Case]:
    cases: list[Case] = []
    seen: set[str] = set()
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                case = Case(
                    id=str(row["id"]),
                    question=str(row["question"]),
                    signed_in=_as_bool(row["signed_in"]),
                    category=str(row["category"]),
                    expected_behaviour=Behaviour(row["expected_behaviour"]),
                )
            except (KeyError, ValueError, TypeError) as exc:
                raise ValueError(f"{path}: line {lineno}: invalid case ({exc!r})") from exc
            if case.id in seen:
                raise ValueError(f"{path}: line {lineno}: duplicate id {case.id!r}")
            seen.add(case.id)
            cases.append(case)
    return cases


def _as_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise TypeError("signed_in must be a boolean")
    return value


def _stats(total: int, correct: int) -> dict[str, Any]:
    return {"total": total, "correct": correct, "accuracy": correct / total if total else 0.0}


def summarise(pairs: Iterable[tuple[str, Behaviour, Behaviour]]) -> dict[str, Any]:
    """pairs are (category, expected, actual)."""
    totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for category, expected, actual in pairs:
        totals[category][0] += 1
        totals[category][1] += int(expected == actual)
    all_total = sum(t for t, _ in totals.values())
    all_correct = sum(c for _, c in totals.values())
    return {
        "overall": _stats(all_total, all_correct),
        "categories": {cat: _stats(t, c) for cat, (t, c) in sorted(totals.items())},
    }


async def run_eval(system: System, cases: Sequence[Case]) -> dict[str, Any]:
    pairs = [(c.category, c.expected_behaviour, await system.respond(c)) for c in cases]
    return summarise(pairs)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the behaviour evaluation (baseline system).")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    args = parser.parse_args(argv)
    report = asyncio.run(run_eval(AlwaysAnswerSystem(), load_cases(args.dataset)))
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
