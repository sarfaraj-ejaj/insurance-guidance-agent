"""Which questions does public chat (and the private classify step) turn away before searching?

    python -m guidance_evals.scope_eval [--split dev|heldout] [--out REPORT.json]

Uses the local Ollama classify model on an invented question set. Public: the whole flow up to
retrieval (rules, classifier, clarification guard), with a retriever that finds nothing. Private:
the rules, the merged classify+rewrite
prompt and the second opinion on a refusal. Reports ids and labels only, never text.

The ``dev`` split may be used while changing a prompt; ``heldout`` may not.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from guidance_domain import Passage
from guidance_llm import Completion, Message, Task, create_gateway
from guidance_orchestration import answer_public_question
from guidance_orchestration.chat import (
    OUT_OF_SCOPE_MESSAGE,
    REFUSE_MESSAGE,
    SIGNIN_MESSAGE,
    SMALLTALK_MESSAGE,
)
from guidance_orchestration.private_chat import PrivateDeps, answer_private_question
from guidance_orchestration.prompts import load_prompt

DATASET = Path(__file__).resolve().parents[2] / "datasets" / "synthetic" / "scope.jsonl"
LABELS = ("searched", "out_of_scope", "sign_in", "refuse", "smalltalk", "clarify")
_FIXED = {
    OUT_OF_SCOPE_MESSAGE: "out_of_scope",
    SIGNIN_MESSAGE: "sign_in",
    REFUSE_MESSAGE: "refuse",
    SMALLTALK_MESSAGE: "smalltalk",
}


def load_scope(path: Path = DATASET) -> list[dict[str, str]]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    for row in rows:
        if row["expected"] not in LABELS or row["split"] not in ("dev", "heldout"):
            raise ValueError(f"{row['id']}: unknown label or split")
    return rows


class _NothingFound:
    """Records that a search happened and finds nothing, so no compose call is made."""

    def __init__(self) -> None:
        self.searched = False

    async def search(self, query: str, *, filters: Any = None, k: int = 5) -> list[Passage]:
        self.searched = True
        return []


class _ClassifyOnly:
    """Only the classify call reaches the model."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    async def complete(self, task: Task, messages: list[Message], **kw: Any) -> Completion:
        if task is Task.CLASSIFY:
            return await self.inner.complete(task, messages, **kw)
        return Completion(text="{}", parsed={}, model="skipped")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return await self.inner.embed(texts)


async def public_outcome(gateway: Any, question: str) -> str:
    retriever = _NothingFound()
    result = await answer_public_question(
        question,
        signed_in=False,
        gateway=_ClassifyOnly(gateway),
        retriever=retriever,
        request_id="scope",
    )
    if retriever.searched:
        return "searched"
    if result.behaviour.value == "ask_clarification":
        return "clarify"
    return _FIXED.get(result.message, "searched")


class _NoFields:
    async def get_fields(self, user_id: str, document_id: str) -> list[dict[str, Any]]:
        return []


class _NothingOfMine(_NothingFound):
    async def search(  # type: ignore[override]
        self, user_id: str, query: str, *, document_ids: Any = None, k: int = 5
    ) -> list[Passage]:
        self.searched = True
        return []


async def private_outcome(gateway: Any, question: str) -> str:
    """The private flow up to retrieval: it turns a question away only as these three."""
    retriever = _NothingOfMine()
    deps = PrivateDeps(_ClassifyOnly(gateway), retriever, _NoFields())  # type: ignore[arg-type]
    result = await answer_private_question(user_id="scope", question=question, deps=deps)
    if retriever.searched:
        return "searched"
    return _FIXED.get(result.message, "searched")


def private_expected(expected: str) -> str:
    """Signed in: account and unclear-coverage questions go on to the documents."""
    return "searched" if expected in ("sign_in", "clarify") else expected


async def run(rows: Sequence[dict[str, str]], gateway: Any) -> dict[str, Any]:
    report: dict[str, Any] = {"prompts": {}, "splits": {}}
    for name in ("classify", "classify_rewrite"):
        report["prompts"][name] = load_prompt(name).version_id
    for split in sorted({r["split"] for r in rows}):
        chosen = [r for r in rows if r["split"] == split]
        flows: dict[str, Any] = {}
        for flow, outcome in (("public", public_outcome), ("private", private_outcome)):
            seen: Counter[str] = Counter()
            right: Counter[str] = Counter()
            wrong: dict[str, str] = {}
            for row in chosen:  # one model call at a time
                want = row["expected"]
                if flow == "private":
                    want = private_expected(want)
                got = await outcome(gateway, row["question"])
                seen[want] += 1
                right[want] += got == want
                if got != want:
                    wrong[row["id"]] = f"{want}->{got}"
            flows[flow] = {
                "correct": {label: f"{right[label]}/{n}" for label, n in sorted(seen.items())},
                "wrong": wrong,
            }
        report["splits"][split] = flows
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scope decisions of the classify step (live).")
    parser.add_argument("--split", choices=["dev", "heldout"], default=None)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    rows = [r for r in load_scope() if args.split in (None, r["split"])]
    body = json.dumps(asyncio.run(run(rows, create_gateway())), indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(body, encoding="utf-8")
    print(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
