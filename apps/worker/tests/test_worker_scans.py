"""Scanned documents through the pipeline with a scripted OCR engine, then with Tesseract."""

import logging
import os
import time
from typing import Any

import pytest
from guidance_ingestion import OcrFailed, OcrTimeout, OcrUnavailable
from guidance_ingestion.scan_fakes import HOSTILE_KINDS, fake_scan, hostile_input
from guidance_ingestion.testing import FakeOcr, fake_policy_pdf, fake_words
from guidance_llm import FakeGateway
from guidance_worker import process_job, run_once
from guidance_worker.loop import sweep_job_dirs
from worker_fakes import Harness

TERMINAL = {"ready", "needs_review", "failed"}


def _scan(tmp_path, scan, replies: Any = None, script=None, gateway=None, **kw):
    if replies is None:
        replies = [fake_words(p.text) for p in scan.pages]
    h = Harness(tmp_path, gateway, ocr=FakeOcr(replies, script=script), **kw)
    h.upload(scan.data, content_type=scan.content_type)
    return h


def _outcome(h):
    return (h.docs.docs["doc1"]["status"], h.docs.docs["doc1"]["error_code"])


async def test_scanned_image_is_stored_with_provenance(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    scan = fake_scan("clean")
    number = scan.fields["policy_number"].value
    quote = next(line for line in scan.pages[0].text.split("\n") if number in line)
    gateway = FakeGateway([{"policy_number": {"value": number, "page": 1, "quote": quote}}], dim=8)
    h = _scan(tmp_path, scan, gateway=gateway)
    await run_once(h.deps)
    assert _outcome(h) == ("ready", None)
    (page,) = h.docs.pages["doc1"]
    assert (page["page"], page["text_source"], page["quality"]) == (1, "ocr", "good")
    assert page["confidence"] == pytest.approx(96) and page["reasons"] == []
    rows = h.passages.rows["doc1"]
    assert rows and {(r["text_source"], r["quality"]) for r in rows} == {("ocr", "good")}
    field = next(f for f in h.docs.fields["doc1"] if f["name"] == "policy_number")
    assert (field["value"], field["text_source"], field["confidence"]) == (number, "ocr", 96)
    assert len(field["bbox"]) == 4 and all(0 <= v <= 1 for v in field["bbox"])
    assert number not in caplog.text and quote not in caplog.text
    assert "Sum Insured" not in caplog.text


async def test_unreadable_page_is_listed_but_not_indexed(tmp_path):
    scan = fake_scan("two_page")
    h = _scan(tmp_path, scan, [fake_words(scan.pages[0].text), []])
    await run_once(h.deps)
    assert _outcome(h) == ("ready", None)
    assert [p["quality"] for p in h.docs.pages["doc1"]] == ["good", "unreadable"]
    assert "no_text" in h.docs.pages["doc1"][1]["reasons"]
    assert {r["page"] for r in h.passages.rows["doc1"]} == {1}


@pytest.mark.parametrize(
    ("script", "replies", "code"),
    [
        (None, [], "low_quality_scan"),
        (
            ("Armenian", 9.0),
            fake_words("garbled text of an unknown kind", confidence=25),
            "unsupported_language",
        ),
    ],
)
async def test_nothing_readable_needs_review(tmp_path, script, replies, code):
    h = _scan(tmp_path, fake_scan("clean"), [replies], script=script)
    await run_once(h.deps)
    assert _outcome(h) == ("needs_review", code)
    assert h.queue.state["job1"] == "done"
    assert h.passages.rows["doc1"] == [] and "doc1" not in h.docs.fields
    assert [p["quality"] for p in h.docs.pages["doc1"]] == ["unreadable"]
    assert h.gateway.embed_calls == []


async def test_reprocessing_that_reads_nothing_clears_the_old_reading(tmp_path):
    h = _scan(tmp_path, fake_scan("clean"), [[]])
    h.docs.fields["doc1"] = [{"name": "policy_number", "value": "FAKE-OLD"}]
    await run_once(h.deps)
    assert all(f["value"] is None for f in h.docs.fields["doc1"])


@pytest.mark.parametrize(
    ("error", "code"),
    [(OcrTimeout("t"), "ocr_timeout"), (OcrFailed("f"), "unreadable_document")],
)
async def test_permanent_ocr_errors(tmp_path, error, code):
    h = _scan(tmp_path, fake_scan("clean"), [error])
    await run_once(h.deps)
    assert _outcome(h) == ("failed", code)
    assert h.queue.state["job1"] == "failed" and h.queue.retry_at["job1"] is None


async def test_missing_engine_is_retried_then_fails(tmp_path):
    h = _scan(tmp_path, fake_scan("clean"), [OcrUnavailable("gone")])
    await run_once(h.deps)
    assert h.queue.state["job1"] == "queued" and h.queue.error["job1"] == "ocr_unavailable"
    h.queue.jobs[0]["attempts"] = 3
    await run_once(h.deps)
    assert _outcome(h) == ("failed", "ocr_unavailable")


async def test_job_reclaimed_too_often_fails_before_processing(tmp_path):
    h = Harness(tmp_path)
    h.upload(fake_policy_pdf(1))
    job = await h.queue.claim("w")
    assert job is not None
    job["attempts"] = 4
    await process_job(job, h.deps)
    assert h.docs.history == [("failed", "too_many_attempts")]
    assert h.queue.state["job1"] == "failed" and h.queue.retry_at["job1"] is None
    assert h.gateway.embed_calls == []


async def test_last_allowed_attempt_is_processed(tmp_path):
    h = Harness(tmp_path)
    h.upload(fake_policy_pdf(1))
    h.queue.jobs[0]["attempts"] = 3
    await run_once(h.deps)
    assert _outcome(h) == ("ready", None)


async def test_old_ocr_not_supported_document_can_be_reprocessed(tmp_path):
    h = _scan(tmp_path, fake_scan("clean"))
    h.docs.docs["doc1"].update(status="needs_review", error_code="ocr_not_supported")
    await run_once(h.deps)
    assert _outcome(h) == ("ready", None)


def test_old_job_directories_are_swept(tmp_path):
    old, new, other = (tmp_path / n for n in ("guidance-job-old", "guidance-job-new", "other"))
    for d in (old, new, other):
        d.mkdir()
        (d / "page.png").write_bytes(b"x")
    past = time.time() - 3600
    os.utime(old, (past, past))
    os.utime(other, (past, past))
    sweep_job_dirs(str(tmp_path))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["guidance-job-new", "other"]


# ---- real Tesseract ------------------------------------------------------------------------


def _self_referencing_pdf() -> bytes:
    return (
        b"%PDF-1.7\n1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [2 0 R] /Count 1 >> endobj\n"
        b"trailer << /Root 1 0 R >>\n%%EOF\n"
    )


@pytest.mark.ocr
async def test_real_ocr_reads_a_scan_and_leaves_no_files(tmp_path):
    root = tmp_path / "jobs"
    root.mkdir()
    scan = fake_scan("clean")
    h = Harness(tmp_path, temp_root=str(root))
    h.upload(scan.data, content_type=scan.content_type)
    await run_once(h.deps)
    assert _outcome(h) == ("ready", None)
    (page,) = h.docs.pages["doc1"]
    assert page["text_source"] == "ocr" and page["engine"].startswith("tesseract ")
    text = " ".join(r["text"] for r in h.passages.rows["doc1"])
    assert scan.fields["policy_number"].value in text
    assert list(root.iterdir()) == []


@pytest.mark.ocr
@pytest.mark.parametrize("kind", [*HOSTILE_KINDS, "self_referencing_pdf"])
async def test_hostile_input_ends_and_the_worker_carries_on(tmp_path, kind):
    root = tmp_path / "jobs"
    root.mkdir()
    h = Harness(tmp_path, temp_root=str(root), parse_timeout_s=30, document_budget_s=60)
    if kind == "self_referencing_pdf":
        h.upload(_self_referencing_pdf())
    else:
        bad = hostile_input(kind)
        h.upload(bad.data, content_type=bad.content_type)
    h.docs.docs["doc2"] = {**h.docs.docs["doc1"], "id": "doc2", "content_type": "application/pdf"}
    h.docs.docs["doc2"]["blob_key"] = h.blobs.put(fake_policy_pdf(1))
    h.queue.add("job2", "doc2")
    start = time.monotonic()
    assert await run_once(h.deps) is True
    assert time.monotonic() - start < 90
    assert h.docs.docs["doc1"]["status"] in TERMINAL - {"ready"}
    assert h.queue.state["job1"] in {"done", "failed"}
    assert await run_once(h.deps) is True
    assert h.docs.docs["doc2"]["status"] == "ready"
    assert list(root.iterdir()) == []
