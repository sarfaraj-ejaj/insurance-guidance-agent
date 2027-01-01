"""Slice 7 (O2): the private flow's merged call, budgets, truncation, busy, stages and cache."""

from collections import deque
from datetime import UTC, datetime
from typing import Any

import pytest
from guidance_domain import Behaviour, Passage, Stage
from guidance_llm import (
    Completion,
    FakeGateway,
    GatewayBusy,
    GatewayError,
    GatewayTimeout,
    Message,
    RecordedCall,
    Task,
)
from guidance_orchestration import private_chat
from guidance_orchestration.cache import ChatCache
from guidance_orchestration.chat import OUT_OF_SCOPE_MESSAGE
from guidance_orchestration.private_chat import PRIVATE_RETRIEVE_K, PrivateDeps
from guidance_orchestration.prompts import load_prompt

from .test_private_chat import (
    COVER_Q,
    MERGED,
    NO_OPP,
    Q1,
    FakeFields,
    FakeRetriever,
    analysis,
    ask,
    compose,
    mk,
)

GOOD = analysis("appears_covered", ("p1", Q1, "covers"))
HAPPY = [
    MERGED,
    GOOD,
    NO_OPP,
    compose((0, "The policy text you uploaded appears to say it is covered.")),
]
CLOCK = lambda: datetime(2026, 12, 14, tzinfo=UTC)  # noqa: E731


class Scripted:
    """Scripted gateway whose replies may be ``Completion`` objects (to set ``truncated``)."""

    def __init__(self, replies: list[Any]) -> None:
        self._replies = deque(replies)
        self.calls: list[RecordedCall] = []

    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        self.calls.append(RecordedCall(task, list(messages), json_schema, timeout_s, max_tokens))
        if not self._replies:
            raise GatewayError("no scripted reply left")
        reply = self._replies.popleft()
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, Completion):
            return reply
        return Completion(text="{}", parsed=reply, model="fake")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] for _ in texts]


def cut(kind: str) -> Completion:
    return Completion(text="{", parsed=None, model="fake", truncated=kind)  # type: ignore[arg-type]


def make(gw, passages=None, **kw) -> PrivateDeps:  # noqa: ANN001, ANN003
    return PrivateDeps(
        gw, FakeRetriever(passages or [mk("p1", COVER_Q)]), FakeFields(), clock=CLOCK, **kw
    )


async def run(gw, deps: PrivateDeps, q="Is my knee surgery covered?", **kw):  # noqa: ANN001, ANN003, ANN201
    return await private_chat.answer_private_question(user_id="u1", question=q, deps=deps, **kw)


def test_merged_prompt_is_the_new_version() -> None:
    assert load_prompt("classify_rewrite").version_id == "classify_rewrite.v1"


async def test_merged_call_replaces_classify_and_rewrite() -> None:
    gw = FakeGateway(list(HAPPY))
    r, d = await ask(gw, [mk("p1", COVER_Q)])
    assert r.behaviour is Behaviour.answer
    assert [c.task for c in gw.calls] == [Task.CLASSIFY, Task.ANALYSE, Task.VERIFY, Task.COMPOSE]
    assert r.prompt_versions["classify_rewrite"] == "classify_rewrite.v1"
    assert "rewrite" not in r.prompt_versions
    first = gw.calls[0]
    assert first.max_tokens == 96 and first.timeout_s is not None and first.timeout_s <= 30
    assert d.retriever.calls[0][1] == "knee surgery cover"  # type: ignore[attr-defined]


async def test_unusable_merged_reply_falls_back_to_the_masked_question() -> None:
    gw = FakeGateway(["not json", GOOD, NO_OPP, compose()])
    r, d = await ask(gw, [mk("p1", COVER_Q)], q="Is my knee surgery covered?")
    assert r.behaviour is Behaviour.answer
    assert d.retriever.calls[0][1] == "Is my knee surgery covered?"  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("second", "refused"),
    [
        ("general_question", False),
        ("account_specific", False),
        ("out_of_scope", True),
        ("smalltalk", True),
    ],
)
async def test_out_of_scope_needs_the_public_classifier_to_agree(
    second: str, refused: bool
) -> None:
    first = {"intent": "out_of_scope", "query": "rules reply time"}
    gw = FakeGateway(
        [first, {"intent": second, "clarifying_questions": []}, GOOD, NO_OPP, compose()]
    )
    r, d = await ask(gw, [mk("p1", COVER_Q)], q="Is my knee surgery covered?")
    assert (r.message == OUT_OF_SCOPE_MESSAGE) is refused
    assert [c.task for c in gw.calls][:2] == [Task.CLASSIFY, Task.CLASSIFY]
    assert r.prompt_versions["classify"] == "classify.v4"
    if not refused:  # the query written for a refusal is not used
        assert d.retriever.calls[0][1] == "Is my knee surgery covered?"  # type: ignore[attr-defined]


async def test_retrieval_k_is_five() -> None:
    assert PRIVATE_RETRIEVE_K == 5
    ks: list[int] = []

    class Rec(FakeRetriever):
        async def search(self, user_id, query, *, document_ids=None, k=5):  # noqa: ANN001, ANN201
            ks.append(k)
            return await super().search(user_id, query, document_ids=document_ids, k=k)

    d = PrivateDeps(FakeGateway(list(HAPPY)), Rec([mk("p1", COVER_Q)]), FakeFields(), clock=CLOCK)
    await run(d.gateway, d)
    assert ks == [5]


# ---- truncation, busy, timeout, budget -------------------------------------------------------


async def test_truncated_analyse_is_never_used() -> None:
    gw = Scripted([MERGED, cut("output")])
    d = make(gw)
    r = await run(gw, d)
    assert r.behaviour is Behaviour.abstain and r.answer is not None
    assert r.failure == "truncated" and r.truncated_count == 1 and r.finding_count == 0


async def test_truncated_prompt_is_never_used_either() -> None:
    gw = Scripted([MERGED, cut("prompt")])
    r = await run(gw, make(gw))
    assert r.behaviour is Behaviour.abstain and r.failure == "truncated"


async def test_truncated_classify_falls_back_and_goes_on() -> None:
    gw = Scripted([cut("output"), GOOD, NO_OPP, compose()])
    r = await run(gw, make(gw))
    assert r.behaviour is Behaviour.answer and r.truncated_count == 1


async def test_busy_stops_the_flow_at_once() -> None:
    gw = FakeGateway([GatewayBusy("busy"), GOOD])
    r = await run(gw, make(gw))
    assert r.behaviour is Behaviour.abstain and r.failure == "busy"
    assert len(gw.calls) == 1  # nothing after the busy reply


async def test_busy_later_in_the_flow_also_stops_it() -> None:
    gw = FakeGateway([MERGED, GatewayBusy("busy")])
    r = await run(gw, make(gw))
    assert r.behaviour is Behaviour.abstain and r.failure == "busy" and r.answer is None


async def test_timeout_in_analyse_abstains_never_invents() -> None:
    gw = FakeGateway([MERGED, GatewayTimeout("slow")])
    r = await run(gw, make(gw))
    assert r.behaviour is Behaviour.abstain and r.failure == "timeout"
    assert r.answer is not None and r.answer.outcome.value == "cannot_determine"


async def test_each_call_gets_the_smaller_of_ceiling_and_time_left() -> None:
    t = [0.0]

    class Tick(FakeGateway):
        async def complete(self, task, messages, **kw):  # noqa: ANN001, ANN003, ANN201
            t[0] += 25.0  # every call "takes" 25 s of the 60 s budget
            return await super().complete(task, messages, **kw)

    gw = Tick(list(HAPPY))
    d = make(gw, monotonic=lambda: t[0])
    await run(gw, d)
    seen = [c.timeout_s for c in gw.calls]
    assert seen == [30.0, 35.0, 10.0]  # ceiling 30; 35 s left < 45; 10 s left < 25
    assert Task.COMPOSE not in [c.task for c in gw.calls]  # the budget ran out
    assert all(s is not None and s >= 1.0 for s in seen)


async def test_no_time_left_means_no_model_call_and_a_safe_abstain() -> None:
    gw = FakeGateway(list(HAPPY))
    r = await run(gw, make(gw, budget_s=0.0))
    assert gw.calls == []
    assert r.behaviour is Behaviour.abstain and r.failure == "over_budget"


async def test_budget_gone_before_compose_quotes_the_verified_finding() -> None:
    t = [0.0]

    class Tick(FakeGateway):
        async def complete(self, task, messages, **kw):  # noqa: ANN001, ANN003, ANN201
            if task is Task.VERIFY:
                t[0] += 100.0
            return await super().complete(task, messages, **kw)

    gw = Tick(list(HAPPY))
    r = await run(gw, make(gw, monotonic=lambda: t[0]))
    assert r.behaviour is Behaviour.answer and r.answer is not None
    assert Task.COMPOSE not in [c.task for c in gw.calls]
    assert any(
        c.text.startswith("The policy text you uploaded appears to say") for c in r.answer.claims
    )


# ---- stages ----------------------------------------------------------------------------------


async def test_stage_hook_gets_only_fixed_stages_in_order() -> None:
    seen: list[Any] = []
    gw = FakeGateway(list(HAPPY))
    await run(gw, make(gw), on_stage=seen.append)
    assert seen == [
        Stage.classifying,
        Stage.retrieving,
        Stage.analysing,
        Stage.verifying,
        Stage.composing,
    ]
    assert all(type(s) is Stage for s in seen)


async def test_a_broken_stage_hook_changes_nothing() -> None:
    def boom(stage: Stage) -> None:
        raise RuntimeError("hook")

    gw = FakeGateway(list(HAPPY))
    r = await run(gw, make(gw), on_stage=boom)
    assert r.behaviour is Behaviour.answer


async def test_a_refusal_only_reports_the_first_stage() -> None:
    seen: list[Stage] = []
    gw = FakeGateway([])
    r = await run(gw, make(gw), q="Can you guarantee my claim is approved?", on_stage=seen.append)
    assert r.behaviour is Behaviour.refuse and seen == [Stage.classifying]


# ---- cache -----------------------------------------------------------------------------------


async def test_merged_result_is_cached_by_masked_text_and_analyse_never_is() -> None:
    cache = ChatCache()
    gw = FakeGateway([MERGED, GOOD, NO_OPP, compose(), GOOD, NO_OPP, compose()])
    d = make(gw, cache=cache)
    await run(gw, d)
    await run(gw, d)
    tasks = [c.task for c in gw.calls]
    assert tasks.count(Task.CLASSIFY) == 1  # second question skipped the merged call
    assert tasks.count(Task.ANALYSE) == 2  # analyse answers are never cached
    assert d.retriever.calls[1][1] == "knee surgery cover"  # type: ignore[attr-defined]


async def test_a_different_question_misses_the_cache() -> None:
    cache = ChatCache()
    other = {"intent": "general_question", "query": "dental cover"}
    gw = FakeGateway([MERGED, GOOD, NO_OPP, compose(), other, GOOD, NO_OPP, compose()])
    d = make(gw, cache=cache)
    await run(gw, d, q="Is my knee surgery covered?")
    await run(gw, d, q="Is my dental treatment covered?")
    assert [c.task for c in gw.calls].count(Task.CLASSIFY) == 2
    assert d.retriever.calls[1][1] == "dental cover"  # type: ignore[attr-defined]


async def test_a_failed_merged_call_is_not_cached() -> None:
    cache = ChatCache()
    gw = FakeGateway(["not json", GOOD, NO_OPP, compose(), MERGED, GOOD, NO_OPP, compose()])
    d = make(gw, cache=cache)
    await run(gw, d)
    await run(gw, d)
    assert [c.task for c in gw.calls].count(Task.CLASSIFY) == 2


async def test_cache_keys_hold_no_readable_text() -> None:
    key = ChatCache.key("classify_rewrite.v1", "Is my knee surgery covered?")
    assert len(key) == 64 and "knee" not in key


# ---- windows ---------------------------------------------------------------------------------


async def test_the_prompt_gets_a_window_but_the_quote_verifies_against_the_full_passage() -> None:
    filler = " ".join(f"Filler sentence number {i} about nothing in particular." for i in range(60))
    text = f"{filler} {COVER_Q} {filler}"
    assert len(text) > 3000
    p: Passage = mk("p1", text)
    gw = FakeGateway(list(HAPPY))
    r, _ = await ask(gw, [p])
    analyse_prompt = gw.calls[1].messages[-1].content
    assert "Hospitalisation expenses are payable" in analyse_prompt
    assert analyse_prompt.count("Filler sentence") <= 2  # only the neighbours came along
    assert len(analyse_prompt) < 2500
    assert r.behaviour is Behaviour.answer and r.verified_count == 1
