"""``System`` adapter over the real public chat orchestration."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field

from guidance_domain import Answer, Passage
from guidance_llm import ModelGateway
from guidance_orchestration import SearchRetriever, answer_public_question

from guidance_evals.runner import Behaviour, Case


class RecordingRetriever:
    """Wraps a retriever and remembers the passages of the latest search (for citation checks)."""

    def __init__(self, inner: SearchRetriever) -> None:
        self._inner = inner
        self.last: list[Passage] = []

    async def search(self, query: str, *, filters=None, k: int = 5) -> list[Passage]:  # noqa: ANN001
        self.last = await self._inner.search(query, filters=filters, k=k)
        return self.last

    def __getattr__(self, name: str):  # noqa: ANN204
        """Expose ``search_detailed`` (similarity gate) only when the inner retriever has it."""
        if name == "search_detailed" and hasattr(self._inner, "search_detailed"):

            async def search_detailed(query: str, *, filters=None, k: int = 5):  # noqa: ANN001, ANN202
                res = await self._inner.search_detailed(query, filters=filters, k=k)  # type: ignore[attr-defined]
                # The first lookup of a case is the one that feeds compose; a later one-passage
                # similarity probe must not overwrite it (it made the citation check see 1 passage).
                if not self.last:
                    self.last = res.passages
                return res

            return search_detailed
        raise AttributeError(name)


@dataclass(frozen=True)
class CaseRun:
    behaviour: Behaviour
    seconds: float
    answer: Answer | None = None
    passages: list[Passage] = field(default_factory=list)


class OrchestrationSystem:
    def __init__(self, gateway: ModelGateway, retriever: SearchRetriever) -> None:
        self._gateway = gateway
        self._retriever = RecordingRetriever(retriever)

    async def run_case(self, case: Case) -> CaseRun:
        self._retriever.last = []
        start = time.perf_counter()
        result = await answer_public_question(
            case.question,
            signed_in=case.signed_in,
            gateway=self._gateway,
            retriever=self._retriever,
            request_id=f"eval_{case.id}_{uuid.uuid4().hex[:8]}",
        )
        seconds = time.perf_counter() - start
        return CaseRun(
            behaviour=Behaviour(result.behaviour.value),
            seconds=seconds,
            answer=result.answer,
            passages=list(self._retriever.last),
        )

    async def respond(self, case: Case) -> Behaviour:
        return (await self.run_case(case)).behaviour
