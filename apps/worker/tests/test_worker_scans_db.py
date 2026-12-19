"""Scans against the real database: provenance rows, reprocessing, reclaim, hostile uploads."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import test_worker_db
from guidance_db import PgDocumentStore, PgJobQueue, PgPrivatePassageStore, make_engine
from guidance_db.urls import derive_app_url, derive_worker_url
from guidance_documents import LocalBlobStore
from guidance_ingestion.scan_fakes import HOSTILE_KINDS, fake_scan, hostile_input
from guidance_llm import FakeGateway
from guidance_worker import Deps, run_once
from sqlalchemy import create_engine, text

Wide1024Gateway = test_worker_db.Wide1024Gateway
owner_url = test_worker_db.owner_url  # the fixture
pytestmark = [pytest.mark.db, pytest.mark.ocr]

USER = "user-a"


class Stack:
    def __init__(self, url: str, root: Path) -> None:
        self.app = make_engine(derive_app_url(url))
        self.worker = make_engine(derive_worker_url(url))
        self.docs, self.queue = PgDocumentStore(self.app), PgJobQueue(self.app)
        self.blobs = LocalBlobStore(root / "blobs")
        self.jobs = root / "jobs"
        self.jobs.mkdir()

    def deps(self, gateway: FakeGateway) -> Deps:
        return Deps(
            queue=PgJobQueue(self.worker),
            documents=PgDocumentStore(self.worker),
            passages=PgPrivatePassageStore(self.worker),
            blobs=self.blobs,
            gateway=gateway,
            temp_root=str(self.jobs),
        )

    async def upload(self, data: bytes, content_type: str, **extra: Any) -> str:
        doc = await self.docs.create(
            USER,
            {
                "kind": "policy",
                "content_type": content_type,
                "size_bytes": len(data),
                "sha256": "0" * 64,
                "blob_key": self.blobs.put(data),
                **extra,
            },
        )
        await self.queue.enqueue(USER, doc["id"])
        return doc["id"]


async def test_scan_rows_reprocessing_and_confirmation(owner_url: str, tmp_path: Path) -> None:
    s = Stack(owner_url, tmp_path)
    scan = fake_scan("clean")
    number = scan.fields["policy_number"].value
    quote = next(line for line in scan.pages[0].text.split("\n") if number in line)
    answer = {"policy_number": {"value": number, "page": 1, "quote": quote}}
    doc_id = await s.upload(
        scan.data, scan.content_type, status="needs_review", error_code="ocr_not_supported"
    )
    deps = s.deps(Wide1024Gateway([answer, answer], dim=32))
    assert await run_once(deps) is True

    got = await s.docs.get(USER, doc_id)
    assert got and (got["status"], got["error_code"]) == ("ready", None)
    (page,) = await s.docs.get_pages(USER, doc_id)
    assert page["text_source"] == "ocr" and page["engine"].startswith("tesseract ")
    states = {f["name"]: f for f in await s.docs.get_field_states(USER, doc_id)}
    read = states["policy_number"]
    assert (read["read_value"], read["read_by"]) == (number, "ocr")
    assert read["confidence"] is not None and len(read["bbox"]) == 4
    hits = await PgPrivatePassageStore(s.app).fulltext(USER, "policy", 10)
    assert hits and {h["text_source"] for h in hits} == {"ocr"}

    await s.docs.add_confirmation(USER, doc_id, "policy_number", "corrected", "MINE-1", 0)
    await s.queue.enqueue(USER, doc_id)
    assert await run_once(deps) is True
    states = {f["name"]: f for f in await s.docs.get_field_states(USER, doc_id)}
    assert (states["policy_number"]["user_value"], states["policy_number"]["version"]) == (
        "MINE-1",
        1,
    )
    assert len(await s.docs.get_pages(USER, doc_id)) == 1
    s.app.dispose()
    s.worker.dispose()


async def test_hostile_uploads_and_stale_job(owner_url: str, tmp_path: Path) -> None:
    s = Stack(owner_url, tmp_path)
    ids = []
    for kind in HOSTILE_KINDS:
        bad = hostile_input(kind)
        ids.append(await s.upload(bad.data, bad.content_type))
    deps = s.deps(Wide1024Gateway([{}], dim=32))
    for _ in ids:
        assert await run_once(deps) is True
    assert await run_once(deps) is False
    for doc_id in ids:
        got = await s.docs.get(USER, doc_id)
        assert got and got["status"] in ("failed", "needs_review")
    assert list(s.jobs.iterdir()) == []

    # a job whose worker died three times is reclaimed once more and failed unprocessed
    scan = fake_scan("clean")
    doc_id = await s.upload(scan.data, scan.content_type)
    owner = create_engine(owner_url)
    with owner.begin() as c:
        c.execute(
            text(
                "UPDATE ingest_job SET state = 'running', attempts = 3, "
                "locked_at = now() - CAST(:age AS interval) WHERE document_id = :d"
            ),
            {"age": timedelta(minutes=30), "d": doc_id},
        )
    owner.dispose()
    assert await run_once(deps) is True
    got = await s.docs.get(USER, doc_id)
    assert got and (got["status"], got["error_code"]) == ("failed", "too_many_attempts")
    assert await s.docs.get_pages(USER, doc_id) == []
    assert not await s.queue.has_open_job(USER, doc_id)
    s.app.dispose()
    s.worker.dispose()
