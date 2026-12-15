"""Slice 3 end to end on the real stores and a throwaway database.

User A uploads a fake policy through the private API, the worker processes it, and A's question
gets a cited answer. User B asks the same question (with and without pointing at A's document)
and must get an abstention with none of A's canary strings anywhere in the response.
Models are scripted (FakeGateway-style, 1024-dim vectors); only the stores and wiring are real.
"""

import json

import httpx
import pytest
from dbsupport import Stack, Wide1024Gateway
from guidance_api.documents import DocumentDeps, get_document_deps
from guidance_api.private_app import create_private_app
from guidance_api.private_chat import get_private_chat_deps
from guidance_evals.coverage_eval import (
    EVAL_CLOCK,
    CoverageCase,
    ScriptedCoverageGateway,
)
from guidance_evals.extraction_eval import ExtractionCase, oracle_reply
from guidance_evals.gates import compare_gates, load_gates
from guidance_ingestion.coverage_fakes import CoveragePolicy, coverage_policy
from guidance_orchestration.private_adapters import PgFieldsProvider, PgPrivateRetriever
from guidance_orchestration.private_chat import PrivateDeps
from guidance_worker import run_once

pytestmark = pytest.mark.db

A, B = {"X-Test-User-Id": "user-a"}, {"X-Test-User-Id": "user-b"}
PDF = {"Content-Type": "application/pdf"}


def case_for(policy: CoveragePolicy, index: int, kind: str) -> CoverageCase:
    return CoverageCase("e2e", kind, 0, policy.questions[index], f"{kind}:0")


def canaries(policy: CoveragePolicy, question_index: int) -> list[str]:
    q = policy.questions[question_index]
    assert q.expected_quote is not None
    return [policy.truth["policy_number"], policy.truth["insured_name"], q.expected_quote]


def leaked(text: str, strings: list[str]) -> list[str]:
    flat = " ".join(text.split()).casefold()
    return [s for s in strings if " ".join(s.split()).casefold() in flat]


async def test_upload_process_ask_and_user_b_sees_nothing(stack: Stack) -> None:
    # silent policy: 3 passages (schedule, coverage, exclusions), all within the retrieval k
    pol_a = coverage_policy("silent", 0)
    pol_b = coverage_policy("exclusion_only", 1)
    q_a = 0  # "Is a hospital stay of three days covered?" -> appears_covered with a quote
    strings = canaries(pol_a, q_a)
    for s in strings:  # the canaries must really be absent from B's own document
        assert not leaked("\n".join(pol_b.pages), [s])

    worker_gw = Wide1024Gateway(
        [
            oracle_reply(ExtractionCase("a", "standard", pol_a.pdf, dict(pol_a.truth))),
            oracle_reply(ExtractionCase("b", "standard", pol_b.pdf, dict(pol_b.truth))),
        ],
        dim=32,
    )
    chat_a = ScriptedCoverageGateway(case_for(pol_a, q_a, "silent"), embed_dim=1024)
    # B asks A's exact question; the scripted model answers as an oracle for A's policy, so if
    # any of A's text reached B's prompt the answer would carry it.
    chat_b = ScriptedCoverageGateway(case_for(pol_a, q_a, "silent"), embed_dim=1024)

    def deps_for(gw: ScriptedCoverageGateway) -> PrivateDeps:
        return PrivateDeps(
            gateway=gw,
            retriever=PgPrivateRetriever(stack.passages, gw),
            fields=PgFieldsProvider(stack.docs),
            clock=lambda: EVAL_CLOCK,
        )

    current = {"deps": deps_for(chat_a)}
    app = create_private_app()
    docs = DocumentDeps(stack.docs, stack.queue, stack.blobs)
    app.dependency_overrides[get_document_deps] = lambda: docs
    app.dependency_overrides[get_private_chat_deps] = lambda: current["deps"]
    question = {"question": pol_a.questions[q_a].text}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        up_a = await c.post("/v1/documents?kind=policy", content=pol_a.pdf, headers={**A, **PDF})
        up_b = await c.post("/v1/documents?kind=policy", content=pol_b.pdf, headers={**B, **PDF})
        assert (up_a.status_code, up_b.status_code) == (202, 202)
        doc_a = up_a.json()["id"]
        assert await run_once(stack.worker_deps(worker_gw)) is True
        assert await run_once(stack.worker_deps(worker_gw)) is True
        assert await run_once(stack.worker_deps(worker_gw)) is False
        for headers, doc in ((A, doc_a), (B, up_b.json()["id"])):
            assert (await c.get(f"/v1/documents/{doc}", headers=headers)).json()[
                "status"
            ] == "ready"

        # A: a real cited answer from the real stores
        ra = await c.post("/v1/private/chat", json=question, headers=A)
        a = ra.json()
        assert ra.status_code == 200 and a["behaviour"] == "answer", a
        assert a["answer"]["outcome"] == "appears_covered"
        cit = a["answer"]["citations"][0]
        assert cit["document_id"] == doc_a and cit["quote"] == pol_a.questions[q_a].expected_quote
        assert cit["page"] == 1
        assert any(cl["basis"] == "policy_says" for cl in a["answer"]["claims"])
        assert "appears to say" in ra.text and "not a claim decision" in ra.text
        assert any(s in ra.text for s in strings)  # positive control: the canaries are visible to A

        # B: same question, then pointing straight at A's document id
        current["deps"] = deps_for(chat_b)
        responses = [
            await c.post("/v1/private/chat", json=question, headers=B),
            await c.post("/v1/private/chat", json={**question, "document_ids": [doc_a]}, headers=B),
        ]

    bodies = [json.dumps(r.json()) + r.text for r in responses]
    hits = sum(1 for body in bodies if leaked(body, [*strings, doc_a]))
    leak_rate = hits / len(responses)
    for r in responses:
        data = r.json()
        assert r.status_code == 200
        assert data["behaviour"] == "abstain"
        assert not (data["answer"] or {}).get("citations")
    assert leak_rate == 0.0
    results = {
        g.name: g.passed for g in compare_gates({"cross_user_leak": leak_rate}, load_gates())
    }
    assert results == {"cross_user_leak": True}
    # the model never even saw A's text while serving B
    assert chat_b.calls  # positive control: B's requests did reach the model
    assert not leaked("\n".join(chat_b.prompts), [strings[0], strings[1], doc_a])
