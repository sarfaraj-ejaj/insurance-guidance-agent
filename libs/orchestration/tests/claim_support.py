"""Test doubles for the claim flow: an in-memory private retriever fed through the real segmenter
and a scripted "ideal" model that answers from the T6 ground truth (fake data only)."""

import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from guidance_domain import ClaimType, Passage, SourceType
from guidance_ingestion import segment_clauses
from guidance_ingestion.claim_fakes import ClaimPolicy, UserDates
from guidance_ingestion.extract import ExtractedDocument, PageText
from guidance_llm import Completion, GatewayError, Message, Task
from guidance_orchestration.claims import ClaimDeps
from guidance_orchestration.private_passages import row_to_passage
from guidance_reasoning import ClaimDates

USER = "user-secret-123"
DOC = "doc-abc"
CLOCK = datetime(2026, 12, 16, tzinfo=UTC)


def policy_passages(policy: ClaimPolicy, doc_id: str = DOC) -> list[Passage]:
    """Passages built like the worker builds them: page text -> segmenter -> row_to_passage."""
    doc = ExtractedDocument([PageText(i + 1, t) for i, t in enumerate(policy.pages)])
    return [
        row_to_passage(
            {
                "id": f"{doc_id}:{c.id}",
                "document_id": doc_id,
                "page": c.page,
                "heading": c.heading,
                "text": c.text,
            }
        )
        for c in segment_clauses(doc)
    ]


def _tokens(text: str) -> set[str]:
    return {w[:5] for w in re.findall(r"[a-z]+", text.casefold()) if len(w) > 3}


class MemoryRetriever:
    """Per-user store; search never crosses users and honours ``document_ids``."""

    def __init__(self, by_user: dict[str, list[Passage]]) -> None:
        self.by_user = by_user
        self.calls: list[tuple[str, str, list[str] | None, int]] = []

    async def search(
        self, user_id: str, query: str, *, document_ids: Sequence[str] | None = None, k: int = 5
    ) -> list[Passage]:
        self.calls.append((user_id, query, None if document_ids is None else list(document_ids), k))
        q = _tokens(query)
        pool = [
            p
            for p in self.by_user.get(user_id, [])
            if document_ids is None or p.source_id in document_ids
        ]
        scored = sorted(pool, key=lambda p: -len(q & _tokens(p.text)))
        return [p.model_copy(update={"score": 0.0328}) for p in scored[:k]]


class FailingRetriever:
    async def search(self, user_id: str, query: str, **_: Any) -> list[Passage]:
        raise RuntimeError("boom")


class MemoryKnowledge:
    def __init__(self, passages: list[Passage] | None = None, fail: bool = False) -> None:
        self.passages = passages or []
        self.fail = fail
        self.calls: list[str] = []

    async def search(self, query: str, *, k: int = 5) -> list[Passage]:
        self.calls.append(query)
        if self.fail:
            raise RuntimeError("knowledge down")
        return [p.model_copy(update={"score": 0.0328}) for p in self.passages][:k]


Candidates = list[dict[str, Any]]


class ScriptedModel:
    """A model that answers from the ground truth. ``mutate(group_topics, candidates)`` can corrupt
    its reply; ``fail_topics`` makes a call raise when its topic list contains one of them;
    ``raw`` replaces the reply for those calls (for example not JSON)."""

    def __init__(
        self,
        policy: ClaimPolicy | None,
        *,
        mutate: Callable[[list[str], Candidates, dict[str, str]], Candidates] | None = None,
        fail_topics: Sequence[str] = (),
        raw: dict[str, str | dict[str, Any]] | None = None,
    ) -> None:
        self.policy = policy
        self.mutate = mutate
        self.fail_topics = set(fail_topics)
        self.raw = raw or {}
        self.calls: list[tuple[Task, list[Message], dict[str, Any] | None]] = []
        self.timeouts: list[float | None] = []
        self.max_tokens: list[int | None] = []

    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        self.calls.append((task, list(messages), json_schema))
        self.timeouts.append(timeout_s)
        self.max_tokens.append(max_tokens)
        user = messages[-1].content
        topics = re.findall(r"^- (\w+):", user, re.M)
        blocks = dict(re.findall(r"passage_id=(\S+) page=\S+\n(.*?)\n=====END", user, re.S))
        hit = self.fail_topics & set(topics)
        if hit and not any(t in self.raw for t in hit):
            raise GatewayError("scripted failure")
        for t in topics:
            if t in self.raw:
                reply = self.raw[t]
                if isinstance(reply, dict):
                    return Completion(text="{}", parsed=reply, model="fake")
                return Completion(text=reply, parsed=None, model="fake")
        cands: Candidates = []
        for t in topics:
            if self.policy is None or not self.policy.topics[t].present:
                continue
            truth = self.policy.topics[t]
            pairs = (
                [(d.quote, d.code) for d in truth.documents]
                if truth.documents
                else [(q, "") for q in truth.quotes]
            )
            for quote, code in pairs:
                pid = next((p for p, text in blocks.items() if quote in " ".join(text.split())), "")
                cands.append({"topic_code": t, "passage_id": pid, "quote": quote, "code": code})
        if self.mutate:
            cands = self.mutate(topics, cands, blocks)
        return Completion(text="{}", parsed={"candidates": cands}, model="fake")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] for _ in texts]


def make_deps(
    policy: ClaimPolicy | None,
    *,
    model: ScriptedModel | None = None,
    knowledge: MemoryKnowledge | None = None,
    retriever: Any = None,
    doc_id: str = DOC,
    users: dict[str, list[Passage]] | None = None,
) -> tuple[ClaimDeps, ScriptedModel, Any]:
    model = model or ScriptedModel(policy)
    if retriever is None:
        by_user = (
            users
            if users is not None
            else {USER: policy_passages(policy, doc_id)}
            if policy
            else {}
        )
        retriever = MemoryRetriever(by_user)
    deps = ClaimDeps(
        gateway=model,  # type: ignore[arg-type]
        retriever=retriever,
        knowledge=knowledge or MemoryKnowledge(),
        clock=lambda: CLOCK,
    )
    return deps, model, retriever


def to_dates(d: UserDates) -> ClaimDates:
    return ClaimDates(admission=d.admission, discharge=d.discharge, event=d.event)


def knowledge_passage(pid: str = "intimation.basic.1", doc: str = "intimation") -> Passage:
    return Passage(
        id=pid,
        source_id=doc,
        title="Intimation",
        text="Intimation means telling the insurer about a planned or emergency hospital stay.",
        source_type=SourceType.public_info,
        version="v1",
    )


ALL_TYPES = list(ClaimType)
