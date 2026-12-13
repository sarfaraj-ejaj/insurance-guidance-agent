import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta

from fpdf import FPDF
from guidance_ingestion import FIELD_NAMES, ExtractedDocument, PageText
from guidance_ingestion.testing import fake_policy_pdf
from guidance_llm import FakeGateway, GatewayError
from guidance_worker import process_job, run_forever, run_once
from guidance_worker.isolation import MAX_PAGES, MAX_TOTAL_CHARS, bound
from worker_fakes import OWNER, Harness


def _blank_pdf() -> bytes:
    pdf = FPDF()
    pdf.add_page()
    return bytes(pdf.output())


async def test_idle_run_once(tmp_path):
    h = Harness(tmp_path)
    assert await run_once(h.deps) is False


async def test_happy_path(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    h = Harness(tmp_path, FakeGateway([{}], dim=8))
    h.upload(fake_policy_pdf(1))
    assert await run_once(h.deps) is True
    doc = h.docs.docs["doc1"]
    assert doc["status"] == "ready" and doc["error_code"] is None
    assert h.docs.history[0][0] == "processing"
    rows = h.passages.rows["doc1"]
    assert rows and all(len(r["embedding"]) == 8 for r in rows)
    assert [f["name"] for f in h.docs.fields["doc1"]] == list(FIELD_NAMES)
    assert all(f["value"] is None for f in h.docs.fields["doc1"])  # fields stay optional
    assert h.queue.state["job1"] == "done"
    assert all(len(b) <= 16 for b in h.gateway.embed_calls)
    # nothing from the document or the owner in logs
    logs = caplog.text
    assert OWNER not in logs
    for r in rows:
        for line in r["text"].splitlines():
            if len(line) > 12:
                assert line not in logs
    assert "FAKE-" not in logs and "Test Person" not in logs


async def test_embeds_in_batches_of_16(tmp_path):
    h = Harness(tmp_path)
    h.upload(fake_policy_pdf(2))
    texts = [f"clause {i}" for i in range(40)]
    out = await __import__("guidance_worker.loop", fromlist=["_embed"])._embed(h.deps, texts)
    assert len(out) == 40 and [len(b) for b in h.gateway.embed_calls] == [16, 16, 8]


async def test_scan_goes_to_needs_review(tmp_path):
    h = Harness(tmp_path)
    h.upload(_blank_pdf())
    assert await run_once(h.deps) is True
    assert h.docs.docs["doc1"]["status"] == "needs_review"
    assert h.docs.docs["doc1"]["error_code"] == "ocr_not_supported"
    assert h.queue.state["job1"] == "done"
    assert "doc1" not in h.passages.rows


async def test_corrupt_pdf_fails_without_retry(tmp_path):
    h = Harness(tmp_path)
    h.upload(b"%PDF-1.7 this is not really a pdf \x00\x01")
    await run_once(h.deps)
    assert h.docs.docs["doc1"]["status"] == "failed"
    assert h.docs.docs["doc1"]["error_code"] == "unreadable_document"
    assert h.queue.state["job1"] == "failed" and h.queue.retry_at["job1"] is None


class _BrokenEmbed(FakeGateway):
    async def embed(self, texts):  # type: ignore[override]
        raise GatewayError("down")


async def test_transient_embedding_error_retries_then_fails(tmp_path):
    now = datetime(2030, 1, 1, tzinfo=UTC)
    h = Harness(tmp_path, _BrokenEmbed([{}, {}, {}], dim=8), now=lambda: now)
    h.upload(fake_policy_pdf(3))
    await run_once(h.deps)  # attempt 1
    assert h.queue.state["job1"] == "queued"
    assert h.queue.retry_at["job1"] == now + timedelta(seconds=30)
    assert h.docs.docs["doc1"]["status"] == "queued"
    h.queue.jobs[0]["attempts"] = 2
    await run_once(h.deps)
    assert h.queue.retry_at["job1"] == now + timedelta(seconds=60)
    h.queue.jobs[0]["attempts"] = 3
    await run_once(h.deps)
    assert h.queue.state["job1"] == "failed" and h.queue.error["job1"] == "embedding_failed"
    assert h.docs.docs["doc1"]["status"] == "failed"
    assert h.docs.docs["doc1"]["error_code"] == "embedding_failed"


async def test_dimension_mismatch_is_permanent(tmp_path):
    h = Harness(tmp_path, FakeGateway([{}], dim=4))
    h.upload(fake_policy_pdf(4))
    await run_once(h.deps)
    assert h.docs.docs["doc1"]["error_code"] == "embedding_dimension_mismatch"
    assert h.queue.state["job1"] == "failed"


async def test_document_deleted_before_start(tmp_path):
    h = Harness(tmp_path)
    h.upload(fake_policy_pdf(5))
    del h.docs.docs["doc1"]
    await run_once(h.deps)
    assert h.queue.state["job1"] == "done" and not h.passages.rows


async def test_blob_missing_completes_quietly(tmp_path):
    h = Harness(tmp_path)
    key = h.upload(fake_policy_pdf(5))
    h.blobs.delete(key)
    await run_once(h.deps)
    assert h.queue.state["job1"] == "done"
    assert h.docs.docs["doc1"]["status"] == "processing"  # untouched beyond the start marker


async def test_document_deleted_while_processing(tmp_path):
    h = Harness(tmp_path)
    h.upload(fake_policy_pdf(6))

    class Vanishing(type(h.passages)):  # type: ignore[misc]
        async def replace_document(self, user_id, doc_id, rows):
            raise LookupError("gone")

    h.deps.passages = Vanishing()
    await run_once(h.deps)
    assert h.queue.state["job1"] == "done"


def _slow(data: bytes, content_type: str) -> ExtractedDocument:
    time.sleep(30)
    return ExtractedDocument([PageText(1, "never")])


async def test_parse_timeout_kills_child(tmp_path):
    h = Harness(tmp_path, parse=_slow, parse_timeout_s=0.5)
    h.upload(fake_policy_pdf(7))
    start = time.monotonic()
    await run_once(h.deps)
    assert time.monotonic() - start < 10
    assert h.docs.docs["doc1"]["error_code"] == "parse_timeout"
    assert h.queue.state["job1"] == "failed"


def _boom(data: bytes, content_type: str) -> ExtractedDocument:
    raise RuntimeError("secret document text SHOULD-NOT-BE-LOGGED")


async def test_unknown_error_is_internal_error_and_not_logged(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    h = Harness(tmp_path, parse=_boom)
    h.upload(fake_policy_pdf(8))
    await run_once(h.deps)
    assert h.docs.docs["doc1"]["error_code"] == "internal_error"
    assert "SHOULD-NOT-BE-LOGGED" not in caplog.text


async def test_run_once_never_raises(tmp_path):
    h = Harness(tmp_path)
    h.upload(fake_policy_pdf(9))

    async def bad_complete(job_id: str) -> None:
        raise RuntimeError("db down")

    h.queue.complete = bad_complete  # type: ignore[method-assign]
    assert await run_once(h.deps) is True

    async def bad_claim(worker_id: str):
        raise RuntimeError("db down")

    h.queue.claim = bad_claim  # type: ignore[method-assign]
    assert await run_once(h.deps) is False


async def test_run_forever_stops_and_finishes_current_job(tmp_path):
    h = Harness(tmp_path)
    h.upload(fake_policy_pdf(10))
    stop = asyncio.Event()
    task = asyncio.create_task(run_forever(h.deps, poll_seconds=0.05, stop_event=stop))
    for _ in range(200):
        if h.queue.state["job1"] == "done":
            break
        await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, 5)
    assert h.queue.state["job1"] == "done"


async def test_process_job_direct(tmp_path):
    h = Harness(tmp_path)
    h.upload(fake_policy_pdf(11))
    job = await h.queue.claim("w")
    assert job is not None
    await process_job(job, h.deps)
    assert h.docs.docs["doc1"]["status"] == "ready"


def test_bound_caps_pages_and_chars():
    doc = ExtractedDocument([PageText(i, "x" * 20_000) for i in range(1, 60)])
    out, truncated = bound(doc)
    assert truncated and len(out.pages) <= MAX_PAGES
    assert sum(len(p.text) for p in out.pages) <= MAX_TOTAL_CHARS
