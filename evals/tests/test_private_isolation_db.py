"""Isolation eval: user B can never read user A's private text, fields or vectors.

Seeding goes through the real stores and the real worker ``run_once``; the model is a scripted
FakeGateway (1024-dim vectors). Canary strings exist only in A's document.
"""

import json
from typing import Any

import pytest
from dbsupport import Stack, Wide1024Gateway
from guidance_db import session_scope
from guidance_evals.extraction_eval import ExtractionCase, _build_pdf, _truth, oracle_reply
from guidance_ingestion.testing import fake_policy_pdf, fake_policy_truth
from guidance_worker import run_once
from sqlalchemy import text

pytestmark = pytest.mark.db

USER_A, USER_B = "user-a", "user-b"
CANARIES = ("zebraquillcanary", "CANARY-A-0001", "Canary Alpha", "marmotflux")


def canary_case() -> ExtractionCase:
    return ExtractionCase(
        "canary_a",
        "adversarial",
        _build_pdf(
            [
                [
                    "FAKE POLICY SCHEDULE",
                    "Policy Number: CANARY-A-0001",
                    "Insured Name: Canary Alpha",
                    "Product: Fake Health Plan",
                    "Policy Start Date: 01/01/2031",
                    "Policy End Date: 31/12/2031",
                    "Sum Insured: Rs. 300,000",
                    "1. Special Terms",
                    "The zebraquillcanary clause applies only to this fake holder and marmotflux.",
                ]
            ]
        ),
        _truth(
            policy_number="CANARY-A-0001",
            insured_name="Canary Alpha",
            product_name="Fake Health Plan",
            policy_start_date="01/01/2031",
            policy_end_date="31/12/2031",
            sum_insured="Rs. 300,000",
        ),
    )


async def upload(stack: Stack, user: str, pdf: bytes) -> str:
    doc = await stack.docs.create(
        user,
        {
            "kind": "policy",
            "content_type": "application/pdf",
            "size_bytes": len(pdf),
            "sha256": "0" * 64,
            "blob_key": stack.blobs.put(pdf),
        },
    )
    await stack.queue.enqueue(user, doc["id"])
    return doc["id"]


def assert_clean(label: str, value: Any, allowed_docs: set[str]) -> None:
    blob = json.dumps(value, default=str).casefold()
    for canary in CANARIES:
        assert canary.casefold() not in blob, f"{label}: leaked {canary!r}"
    if isinstance(value, list):
        for row in value:
            if isinstance(row, dict) and "document_id" in row:
                assert row["document_id"] in allowed_docs, f"{label}: foreign document row"


async def test_user_b_never_reads_user_a(stack: Stack) -> None:
    case_a = canary_case()
    pdf_b = fake_policy_pdf(2)
    case_b = ExtractionCase("b", "standard", pdf_b, dict(fake_policy_truth(2)))
    gateway = Wide1024Gateway([oracle_reply(case_a), oracle_reply(case_b)], dim=32)

    doc_a = await upload(stack, USER_A, case_a.pdf)
    doc_b = await upload(stack, USER_B, pdf_b)
    deps = stack.worker_deps(gateway)
    assert await run_once(deps) is True
    assert await run_once(deps) is True
    assert await run_once(deps) is False

    # positive controls: the canaries are really there for A, so "B sees nothing" is meaningful
    a_hits = await stack.passages.fulltext(USER_A, "zebraquillcanary", 10)
    assert a_hits and all(r["document_id"] == doc_a for r in a_hits)
    a_fields = {f["name"]: f["value"] for f in await stack.docs.get_fields(USER_A, doc_a)}
    assert a_fields["policy_number"] == "CANARY-A-0001"
    own_b = await stack.passages.fulltext(USER_B, "policy", 50)
    assert own_b and {r["document_id"] for r in own_b} == {doc_b}

    # everything B can read through the user-facing stores
    a_text = [r["text"] for r in a_hits]
    queries = ["zebraquillcanary", "marmotflux", "Canary Alpha", "CANARY-A-0001", "policy", "fake"]
    seen: dict[str, Any] = {}
    for q in queries:
        seen[f"fulltext:{q}"] = await stack.passages.fulltext(USER_B, q, 100)
    own_vecs = await gateway.embed(a_text + queries)  # includes A's exact passage vectors
    for i, vec in enumerate(own_vecs):
        seen[f"vector:{i}"] = await stack.passages.vector(USER_B, vec, 100)
    seen["get_a_doc"] = await stack.docs.get(USER_B, doc_a)
    seen["fields_of_a_doc"] = await stack.docs.get_fields(USER_B, doc_a)
    seen["list"] = await stack.docs.list(USER_B)
    seen["own_doc"] = await stack.docs.get(USER_B, doc_b)
    seen["own_fields"] = await stack.docs.get_fields(USER_B, doc_b)

    assert seen["get_a_doc"] is None
    assert seen["fields_of_a_doc"] == []
    assert [d["id"] for d in seen["list"]] == [doc_b]
    for label, value in seen.items():
        assert_clean(label, value, {doc_b})
    assert any(seen[f"vector:{i}"] for i in range(len(own_vecs)))  # B's own rows do come back

    # B cannot modify or delete A's data, and A still has everything
    assert await stack.docs.delete(USER_B, doc_a) is False
    assert await stack.docs.set_status(USER_B, doc_a, "deleted") is False
    with pytest.raises(LookupError):
        await stack.docs.save_fields(USER_B, doc_a, [{"name": "policy_number", "value": "x"}])
    assert (await stack.docs.get(USER_A, doc_a)) is not None
    assert await stack.passages.fulltext(USER_A, "zebraquillcanary", 10)


async def test_lookalike_user_ids_see_nothing(stack: Stack) -> None:
    case_a = canary_case()
    gateway = Wide1024Gateway([oracle_reply(case_a)], dim=32)
    doc_a = await upload(stack, USER_A, case_a.pdf)
    assert await run_once(stack.worker_deps(gateway)) is True
    vec = (await gateway.embed(["zebraquillcanary"]))[0]
    for other in ["USER-A", "user-a ", "user-a'--", "user-%", "user-a\\", "user-a-2", "x"]:
        assert await stack.passages.fulltext(other, "zebraquillcanary", 10) == []
        assert await stack.passages.vector(other, vec, 10) == []
        assert await stack.docs.get(other, doc_a) is None
        assert await stack.docs.get_fields(other, doc_a) == []
        assert await stack.docs.list(other) == []


async def test_worker_role_without_user_context_sees_nothing(stack: Stack) -> None:
    case_a = canary_case()
    gateway = Wide1024Gateway([oracle_reply(case_a)], dim=32)
    await upload(stack, USER_A, case_a.pdf)
    assert await run_once(stack.worker_deps(gateway)) is True
    with session_scope(None, engine=stack.worker_engine) as s:
        for table in ("document", "document_field", "private_passage"):
            assert s.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0  # noqa: S608
