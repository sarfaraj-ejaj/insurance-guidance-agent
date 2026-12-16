"""End to end on the real stores and real sessions: login -> upload -> worker run_once -> GET shows
ready with fields. Users log in through /v1/auth/otp/request + /verify (in-memory sender)."""

from collections.abc import Callable

import pytest
from authsupport import PDF, AuthRig, fake_phone
from dbsupport import Stack, Wide1024Gateway
from guidance_evals.extraction_eval import ExtractionCase, oracle_reply
from guidance_ingestion import FIELD_NAMES
from guidance_ingestion.testing import fake_policy_pdf, fake_policy_truth
from guidance_worker import run_once

pytestmark = pytest.mark.db


async def test_upload_process_and_read_back(stack: Stack, make_rig: Callable[..., AuthRig]) -> None:
    seed = 3
    pdf, truth = fake_policy_pdf(seed), fake_policy_truth(seed)
    gateway = Wide1024Gateway(
        [oracle_reply(ExtractionCase("e2e", "standard", pdf, dict(truth)))], dim=32
    )
    rig = make_rig()
    async with rig.client() as c:
        user_a = await rig.login(c, fake_phone(1))
        user_b = await rig.login(c, fake_phone(2))
        r = await c.post("/v1/documents?kind=policy", content=pdf, headers={**user_a.h, **PDF})
        assert r.status_code == 202
        doc_id = r.json()["id"]
        queued = (await c.get(f"/v1/documents/{doc_id}", headers=user_a.h)).json()
        assert queued["status"] == "queued" and queued["fields"] == []

        assert await run_once(stack.worker_deps(gateway)) is True
        assert await run_once(stack.worker_deps(gateway)) is False

        got = (await c.get(f"/v1/documents/{doc_id}", headers=user_a.h)).json()
        assert (got["status"], got["error_code"]) == ("ready", None)
        by_name = {f["name"]: f for f in got["fields"]}
        assert set(by_name) == set(FIELD_NAMES)
        for name in FIELD_NAMES:
            assert by_name[name]["value"] == truth[name]
            assert by_name[name]["quote"] and by_name[name]["page"] == 1

        assert (await c.get(f"/v1/documents/{doc_id}", headers=user_b.h)).status_code == 404
        assert (await c.get("/v1/documents", headers=user_b.h)).json() == {"documents": []}
        assert (await c.get("/v1/documents")).status_code == 401  # no session, no identity
    assert await stack.passages.fulltext(user_a.user_id, "policy", 10)
    assert await stack.passages.fulltext(user_b.user_id, "policy", 10) == []
