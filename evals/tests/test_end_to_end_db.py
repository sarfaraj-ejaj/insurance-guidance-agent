"""End to end on the real stores: API upload -> worker run_once -> GET shows ready with fields."""

import httpx
import pytest
from dbsupport import Stack, Wide1024Gateway
from guidance_api.documents import DocumentDeps, get_document_deps
from guidance_api.private_app import create_private_app
from guidance_evals.extraction_eval import ExtractionCase, oracle_reply
from guidance_ingestion import FIELD_NAMES
from guidance_ingestion.testing import fake_policy_pdf, fake_policy_truth
from guidance_worker import run_once

pytestmark = pytest.mark.db


async def test_upload_process_and_read_back(stack: Stack) -> None:
    seed = 3
    pdf, truth = fake_policy_pdf(seed), fake_policy_truth(seed)
    gateway = Wide1024Gateway(
        [oracle_reply(ExtractionCase("e2e", "standard", pdf, dict(truth)))], dim=32
    )
    app = create_private_app()
    deps = DocumentDeps(stack.docs, stack.queue, stack.blobs)
    app.dependency_overrides[get_document_deps] = lambda: deps
    a = {"X-Test-User-Id": "user-a", "Content-Type": "application/pdf"}
    b = {"X-Test-User-Id": "user-b"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/v1/documents?kind=policy", content=pdf, headers=a)
        assert r.status_code == 202
        doc_id = r.json()["id"]
        queued = (await c.get(f"/v1/documents/{doc_id}", headers=a)).json()
        assert queued["status"] == "queued" and queued["fields"] == []

        assert await run_once(stack.worker_deps(gateway)) is True
        assert await run_once(stack.worker_deps(gateway)) is False

        got = (await c.get(f"/v1/documents/{doc_id}", headers=a)).json()
        assert (got["status"], got["error_code"]) == ("ready", None)
        by_name = {f["name"]: f for f in got["fields"]}
        assert set(by_name) == set(FIELD_NAMES)
        for name in FIELD_NAMES:
            assert by_name[name]["value"] == truth[name]
            assert by_name[name]["quote"] and by_name[name]["page"] == 1

        assert (await c.get(f"/v1/documents/{doc_id}", headers=b)).status_code == 404
        assert (await c.get("/v1/documents", headers=b)).json() == {"documents": []}
    assert await stack.passages.fulltext("user-a", "policy", 10)
    assert await stack.passages.fulltext("user-b", "policy", 10) == []
