import pytest
from guidance_domain import Behaviour
from guidance_llm import FakeGateway, Task
from guidance_orchestration import answer_public_question
from guidance_orchestration.chat import MIN_TOP_SIMILARITY
from guidance_retrieval import Filters, SearchResult

from .conftest import compose_ok
from .test_chat import GENERAL, REWRITE, run

CLARIFY = {"intent": "needs_clarification", "clarifying_questions": ["Which policy?"]}

DEFINITIONAL = [
    "What is a deductible?",
    "What does a waiting period mean?",
    "How does a cashless claim work?",
    "What is the difference between a deductible and a co-payment?",
    "What should I keep for a claim?",
    "Why can't I use some benefits right after buying the policy?",
    "The insurer asked for more details, does that mean my claim is rejected?",
    "Can the insurer still refuse some items from the final bill?",
    "Which page of the policy shows the premium?",
    "Is a claim guaranteed to be paid?",
]


@pytest.mark.parametrize("question", DEFINITIONAL)
async def test_definitional_question_is_not_clarified(make_retriever, question: str) -> None:  # noqa: ANN001
    gw = FakeGateway([CLARIFY, REWRITE, compose_ok()])
    r = await run(gw, make_retriever, question, signed_in=True)
    assert r.behaviour is Behaviour.answer


@pytest.mark.parametrize(
    "question",
    [
        "Is the damage to my vehicle covered?",
        "Will the insurer pay for my hospital stay?",
        "Can I get money back for the tests the doctor asked for?",
        "My bike got damaged in the rain, can I claim for it?",
    ],
)
async def test_coverage_question_still_clarified(make_retriever, question: str) -> None:  # noqa: ANN001
    gw = FakeGateway([CLARIFY])
    r = await run(gw, make_retriever, question, signed_in=True)
    assert r.behaviour is Behaviour.ask_clarification


class StubDetailed:
    """Wraps a real retriever and reports a chosen raw similarity per query text."""

    def __init__(self, inner, sims: dict[str, float | None], default: float | None) -> None:  # noqa: ANN001
        self._inner, self._sims, self._default = inner, sims, default

    async def search(self, query: str, *, filters: Filters | None = None, k: int = 5):  # noqa: ANN201
        return await self._inner.search(query, filters=filters, k=k)

    async def search_detailed(self, query: str, *, filters: Filters | None = None, k: int = 5):  # noqa: ANN201
        res = await self._inner.search_detailed(query, filters=filters, k=k)
        return SearchResult(res.passages, self._sims.get(query, self._default), res.fulltext_hits)


async def run_stub(gw, retriever, question="What does a waiting period mean?"):  # noqa: ANN001, ANN201
    return await answer_public_question(
        question, signed_in=False, gateway=gw, retriever=retriever, request_id="r"
    )


async def test_low_similarity_abstains_without_compose(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway([GENERAL, REWRITE, compose_ok()])
    stub = StubDetailed(make_retriever(gw), {}, MIN_TOP_SIMILARITY - 0.05)
    r = await run_stub(gw, stub)
    assert r.behaviour is Behaviour.abstain
    assert Task.COMPOSE not in [c.task for c in gw.calls]


async def test_either_query_may_carry_the_similarity(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway([GENERAL, REWRITE, compose_ok()])
    low, high = MIN_TOP_SIMILARITY - 0.1, MIN_TOP_SIMILARITY + 0.1
    stub = StubDetailed(make_retriever(gw), {"waiting period meaning": low}, high)
    assert (await run_stub(gw, stub)).behaviour is Behaviour.answer


async def test_unknown_similarity_does_not_block(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway([GENERAL, REWRITE, compose_ok()])
    stub = StubDetailed(make_retriever(gw), {}, None)
    assert (await run_stub(gw, stub)).behaviour is Behaviour.answer
