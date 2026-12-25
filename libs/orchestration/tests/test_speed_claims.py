"""Slice 7 (O2): claim flow batching, budgets, truncation, progress, parallel groups, cache."""

from typing import Any

import pytest
from guidance_domain import ClaimType
from guidance_ingestion.claim_fakes import claim_policy
from guidance_llm import GatewayBusy, GatewayTimeout
from guidance_orchestration import claims
from guidance_orchestration.cache import CandidateCache
from guidance_orchestration.claims import ClaimDeps, ClaimUnavailable, generate_claim_plan
from guidance_reasoning import Candidate, topics_for
from guidance_reasoning.claim_catalogue import GROUP_STEPS

from .claim_support import (
    DOC,
    USER,
    MemoryRetriever,
    ScriptedModel,
    make_deps,
    policy_passages,
    to_dates,
)
from .test_claims import FULL

POLICY = claim_policy("standard", 0)
HASHES = {DOC: "sha-1"}


class BatchRetriever(MemoryRetriever):
    """MemoryRetriever with the optional ``search_many`` (one embedding call for all queries)."""

    def __init__(self, by_user: dict) -> None:  # type: ignore[type-arg]
        super().__init__(by_user)
        self.many_calls: list[list[str]] = []
        self.singles = 0

    async def search(self, user_id, query, *, document_ids=None, k=5):  # noqa: ANN001, ANN201
        self.singles += 1
        return await super().search(user_id, query, document_ids=document_ids, k=k)

    async def search_many(self, user_id, queries, *, document_ids=None, k=5):  # noqa: ANN001, ANN201
        self.many_calls.append(list(queries))
        return [
            await MemoryRetriever.search(self, user_id, q, document_ids=document_ids, k=k)
            for q in queries
        ]


async def gen(deps: ClaimDeps, claim_type=ClaimType.cashless, **kw):  # noqa: ANN001, ANN003, ANN201
    return await generate_claim_plan(
        user_id=kw.pop("user_id", USER),
        claim_type=claim_type,
        document_ids=[DOC],
        dates=to_dates(FULL),
        deps=deps,
        **kw,
    )


def with_(deps: ClaimDeps, **kw: Any) -> ClaimDeps:
    from dataclasses import replace

    return replace(deps, **kw)


def codes(result) -> list[tuple[str, bool]]:  # noqa: ANN001
    return [(i.item_code, i.found) for i in result.items]


# ---- limits ----------------------------------------------------------------------------------


def test_group_passage_cap_is_a_deps_setting() -> None:
    assert claims.MAX_GROUP_PASSAGES <= 6
    assert ClaimDeps.__dataclass_fields__["max_group_passages"].default == claims.MAX_GROUP_PASSAGES


@pytest.mark.parametrize("cap", [3, 5, 6])
async def test_no_group_prompt_has_more_passages_than_the_cap(cap: int) -> None:
    deps, model, _ = make_deps(POLICY)
    await gen(with_(deps, max_group_passages=cap))
    for _task, messages, _schema in model.calls:
        assert messages[-1].content.count("=====END_UNTRUSTED_DOCUMENT_") <= cap


# ---- batch embedding -------------------------------------------------------------------------


async def test_all_queries_are_batched_into_one_search_many_call() -> None:
    plain, _, _ = make_deps(POLICY)
    expected = await gen(plain)
    retriever = BatchRetriever({USER: policy_passages(POLICY)})
    deps, _, _ = make_deps(POLICY, retriever=retriever)
    result = await gen(deps)
    assert len(retriever.many_calls) == 1 and retriever.singles == 0
    queries = retriever.many_calls[0]
    assert len(queries) == len(set(queries)) and len(queries) > 3
    assert codes(result) == codes(expected)


async def test_a_failed_batch_falls_back_to_single_searches() -> None:
    class Broken(BatchRetriever):
        async def search_many(self, *a, **k):  # noqa: ANN002, ANN003, ANN201
            raise RuntimeError("embedding down")

    retriever = Broken({USER: policy_passages(POLICY)})
    deps, _, _ = make_deps(POLICY, retriever=retriever)
    plain, _, _ = make_deps(POLICY)
    assert codes(await gen(deps)) == codes(await gen(plain))
    assert retriever.singles > 0  # each group searched on its own


# ---- budgets, truncation, busy ---------------------------------------------------------------


async def test_every_group_call_is_bounded_in_time_and_tokens() -> None:
    deps, model, _ = make_deps(POLICY)
    await gen(deps)
    assert all(t is not None and 0 < t <= 60 for t in model.timeouts)
    assert model.max_tokens == [480, 960, 600]


async def test_the_budget_caps_a_call_below_the_group_ceiling() -> None:
    deps, model, _ = make_deps(POLICY)
    await gen(with_(deps, budget_s=30.0))
    assert model.timeouts[0] is not None and model.timeouts[0] <= 30.0


async def test_no_budget_left_means_no_model_call_and_unavailable() -> None:
    deps, model, _ = make_deps(POLICY)
    with pytest.raises(ClaimUnavailable):
        await gen(with_(deps, budget_s=0.0))
    assert model.calls == []


async def test_later_groups_fail_when_the_budget_runs_out() -> None:
    t = [0.0]

    class Slow(ScriptedModel):
        async def complete(self, *a, **k):  # noqa: ANN002, ANN003, ANN201
            out = await super().complete(*a, **k)
            t[0] += 100.0  # the first call uses up the 120 s... almost
            return out

    model = Slow(POLICY)
    deps, _, _ = make_deps(POLICY, model=model)
    result = await gen(with_(deps, monotonic=lambda: t[0]))
    assert len(model.calls) == 2  # third group had under 1 s left: never asked
    assert result.counts.groups_failed == 1


class Truncating(ScriptedModel):
    def __init__(self, policy, kind: str, only: str | None = None) -> None:  # noqa: ANN001
        super().__init__(policy)
        self.kind, self.only = kind, only

    async def complete(self, task, messages, **kw):  # noqa: ANN001, ANN003, ANN201
        out = await super().complete(task, messages, **kw)
        if self.only is None or f"- {self.only}:" in messages[-1].content:
            return out.model_copy(update={"truncated": self.kind})
        return out


@pytest.mark.parametrize("kind", ["output", "prompt"])
async def test_a_truncated_group_is_failed_not_used(kind: str) -> None:
    topic = next(t for t in topics_for(ClaimType.cashless) if t.group == GROUP_STEPS)
    model = Truncating(POLICY, kind, only=topic.code)
    deps, _, _ = make_deps(POLICY, model=model)
    ok, _, _ = await _plain()
    result = await gen(deps)
    assert result.counts.groups_failed == 1 and result.counts.groups_truncated == 1
    assert not next(i for i in result.items if i.item_code == topic.code).found
    assert len(result.items) <= len(ok.items)


async def _plain():  # noqa: ANN202
    from .test_claims import run

    return await run(POLICY, ClaimType.cashless)


async def test_every_group_truncated_is_unavailable() -> None:
    deps, _, _ = make_deps(POLICY, model=Truncating(POLICY, "output"))
    with pytest.raises(ClaimUnavailable):
        await gen(deps)


async def test_busy_gateway_is_unavailable_with_a_busy_code() -> None:
    class Busy(ScriptedModel):
        async def complete(self, *a, **k):  # noqa: ANN002, ANN003, ANN201
            raise GatewayBusy("busy")

    deps, _, _ = make_deps(POLICY, model=Busy(POLICY))
    with pytest.raises(ClaimUnavailable) as e:
        await gen(deps)
    assert e.value.code == "gateway_busy" and e.value.status == 503


async def test_a_timeout_in_every_group_is_plain_unavailable() -> None:
    class Slow(ScriptedModel):
        async def complete(self, *a, **k):  # noqa: ANN002, ANN003, ANN201
            raise GatewayTimeout("slow")

    deps, _, _ = make_deps(POLICY, model=Slow(POLICY))
    with pytest.raises(ClaimUnavailable) as e:
        await gen(deps)
    assert e.value.code == "claim_unavailable"


# ---- progress, parallel ----------------------------------------------------------------------


async def test_progress_reports_only_counts() -> None:
    seen: list[tuple[Any, Any]] = []
    deps, _, _ = make_deps(POLICY)
    await gen(deps, on_progress=lambda d, n: seen.append((d, n)))
    assert seen == [(1, 3), (2, 3), (3, 3)]
    assert all(type(x) is int for pair in seen for x in pair)


async def test_a_broken_progress_hook_changes_nothing() -> None:
    def boom(done: int, total: int) -> None:
        raise RuntimeError("hook")

    deps, _, _ = make_deps(POLICY)
    plain, _, _ = make_deps(POLICY)
    assert codes(await gen(deps, on_progress=boom)) == codes(await gen(plain))


async def test_groups_are_sequential_by_default_and_parallel_on_request() -> None:
    assert ClaimDeps.__dataclass_fields__["parallel_groups"].default is False
    seq_deps, seq_model, _ = make_deps(POLICY)
    seq = await gen(seq_deps)
    par_deps, par_model, _ = make_deps(POLICY)
    seen: list[tuple[int, int]] = []
    par = await gen(
        with_(par_deps, parallel_groups=True), on_progress=lambda d, n: seen.append((d, n))
    )
    assert codes(par) == codes(seq)  # same checklist in the same order
    assert len(par_model.calls) == len(seq_model.calls) == 3
    assert seen == [(1, 3), (2, 3), (3, 3)]


# ---- cache -----------------------------------------------------------------------------------


def cached_deps(**kw: Any) -> tuple[ClaimDeps, ScriptedModel, CandidateCache]:
    cache = CandidateCache()
    deps, model, _ = make_deps(POLICY, **kw)
    return with_(deps, cache=cache), model, cache


async def test_second_build_for_unchanged_documents_asks_the_model_nothing() -> None:
    deps, model, _ = cached_deps()
    first = await gen(deps, document_hashes=HASHES)
    assert len(model.calls) == 3
    second = await gen(deps, document_hashes=HASHES)
    assert len(model.calls) == 3 and second.counts.cache_hits == 3
    assert codes(second) == codes(first)


async def test_a_changed_document_misses() -> None:
    deps, model, _ = cached_deps()
    await gen(deps, document_hashes=HASHES)
    await gen(deps, document_hashes={DOC: "sha-2"})
    assert len(model.calls) == 6


async def test_no_hashes_means_no_cache() -> None:
    deps, model, _ = cached_deps()
    await gen(deps)
    await gen(deps)
    assert len(model.calls) == 6
    await gen(deps, document_hashes={})  # a hash missing for a chosen document
    assert len(model.calls) == 9


async def test_another_user_never_gets_the_first_users_entry() -> None:
    other = "user-other-456"
    passages = policy_passages(POLICY)
    deps, model, _ = cached_deps(users={USER: passages, other: passages})
    await gen(deps, document_hashes=HASHES)
    result = await gen(deps, document_hashes=HASHES, user_id=other)
    assert len(model.calls) == 6 and result.counts.cache_hits == 0


async def test_a_cached_candidate_is_verified_again() -> None:
    """A poisoned entry (a quote that is not in the document) cannot become an item."""
    deps, model, cache = cached_deps()
    await gen(deps, document_hashes=HASHES)
    topics = topics_for(ClaimType.cashless)
    group = GROUP_STEPS
    topic = next(t for t in topics if t.group == group)
    prompt = claims._prompt_for(group, [t for t in topics if t.group == group])
    key = CandidateCache.key(USER, HASHES, group, prompt.version_id, prompt.schema)
    cache.put(
        key,
        [Candidate(topic_code=topic.code, passage_id="x", quote="Invented clause text.", code="")],
    )
    result = await gen(deps, document_hashes=HASHES)
    item = next(i for i in result.items if i.item_code == topic.code)
    assert not item.found
    assert len(model.calls) == 3  # served from the cache, not asked again


async def test_a_failed_group_is_not_cached() -> None:
    class Flaky(ScriptedModel):
        n = 0

        async def complete(self, *a, **k):  # noqa: ANN002, ANN003, ANN201
            Flaky.n += 1
            if Flaky.n == 1:
                raise GatewayTimeout("slow")
            return await super().complete(*a, **k)

    deps, model, cache = cached_deps(model=Flaky(POLICY))
    first = await gen(deps, document_hashes=HASHES)
    assert first.counts.groups_failed == 1
    second = await gen(deps, document_hashes=HASHES)
    assert second.counts.groups_failed == 0 and second.counts.cache_hits == 2
