"""Library ingestion jobs (Slice 9, D8): limited child, library limits, private jobs unchanged."""

import asyncio
import hashlib
import json
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from child_probe import loaded_modules
from fpdf import FPDF
from guidance_ingestion import LIBRARY_LIMITS, ExtractedDocument, PageText, Word
from guidance_ingestion.testing import fake_policy_pdf
from guidance_llm import FakeGateway
from guidance_orchestration.library_flow import LibraryExtractError
from guidance_worker import run_once
from guidance_worker.isolation import (
    JOB_DIR_PREFIX,
    LIBRARY_JOB_DIR_PREFIX,
    ParseOutcome,
    parse_isolated,
)
from guidance_worker.library import LIBRARY_JOB_TIMEOUT_S, extracted_or_raise
from guidance_worker.loop import sweep_job_dirs
from worker_fakes import Harness

SECRET = "Invented clause wording that must never reach a log line."


def invented_pdf(pages: int) -> bytes:
    pdf = FPDF()
    pdf.set_font("helvetica", size=11)
    for n in range(1, pages + 1):
        pdf.add_page()
        pdf.multi_cell(0, 8, f"{n}. {SECRET} Page number {n}.")
    return bytes(pdf.output())


class FakeLibraryQueue:
    def __init__(self) -> None:
        self.jobs: list[dict[str, Any]] = []
        self.rows: list[dict[str, Any]] = []
        self.done: list[str] = []
        self.failed: list[tuple[str, str, datetime | None]] = []
        self.claims = 0

    async def claim(self, worker_id: str) -> dict[str, Any] | None:
        self.claims += 1
        return self.jobs.pop(0) if self.jobs else None

    async def add_passages(self, job_id: str, worker_id: str, rows: Any) -> None:
        self.rows = [dict(r) for r in rows]

    async def complete(self, job_id: str, worker_id: str) -> None:
        self.done.append(job_id)

    async def fail(
        self, job_id: str, worker_id: str, error_code: str, retry_at: datetime | None = None
    ) -> None:
        self.failed.append((job_id, error_code, retry_at))


def harness(tmp_path, data: bytes | None = None, **kw: Any) -> tuple[Harness, FakeLibraryQueue]:
    queue = FakeLibraryQueue()
    h = Harness(tmp_path, library_queue=queue, **kw)
    if data is not None:
        queue.jobs.append(
            {
                "id": "lj1",
                "version_id": "v1",
                "attempts": 1,
                "blob_key": h.blobs.put(data),
                "file_sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return h, queue


async def test_library_job_is_parsed_in_the_child_and_staged(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    h, queue = harness(tmp_path, invented_pdf(60))
    assert await run_once(h.deps) is True
    assert queue.done == ["lj1"] and queue.failed == []
    # more than the 40 pages a user upload keeps: nothing is cut
    assert {r["page"] for r in queue.rows} == set(range(1, 61))
    assert all(r["embedding"] for r in queue.rows)
    assert SECRET not in caplog.text
    assert await run_once(h.deps) is False


async def test_private_jobs_go_first(tmp_path):
    h, queue = harness(tmp_path, invented_pdf(1))
    h.upload(fake_policy_pdf(1))
    await run_once(h.deps)
    assert h.docs.docs["doc1"]["status"] == "ready"
    assert queue.claims == 0 and queue.done == []
    await run_once(h.deps)
    assert queue.done == ["lj1"]


async def test_worker_without_a_library_queue_is_idle(tmp_path):
    assert await run_once(Harness(tmp_path).deps) is False


async def test_over_the_page_limit_is_refused(tmp_path):
    assert LIBRARY_LIMITS.max_pages == 300
    h, queue = harness(tmp_path, invented_pdf(301))
    await run_once(h.deps)
    assert queue.failed == [("lj1", "unreadable", None)] and queue.rows == []


def _environment(data: bytes, content_type: str) -> ExtractedDocument:
    return ExtractedDocument([PageText(1, "1. " + json.dumps(sorted(os.environ)))])


async def test_library_child_has_the_clean_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("GUIDANCE_DATABASE_URL", "postgresql://SECRET-VALUE")
    h, queue = harness(tmp_path, invented_pdf(1), library_parse=_environment)
    await run_once(h.deps)
    text = " ".join(r["text"] for r in queue.rows)
    assert "TMPDIR" in text and "GUIDANCE" not in text


def _words(data: bytes, content_type: str) -> ExtractedDocument:
    word = Word("abc", 90, (0, 0, 1, 1), 0, 3)
    return ExtractedDocument([PageText(1, "abc", words=(word,))])


def test_word_boxes_do_not_come_back_from_a_library_job():
    out = parse_isolated(b"x", "application/pdf", parse=_words, limits=LIBRARY_LIMITS)
    assert out.doc is not None and out.doc.pages[0].words == ()
    out = parse_isolated(b"x", "application/pdf", parse=_words)
    assert out.doc is not None and out.doc.pages[0].words  # private jobs keep them


def _too_long(data: bytes, content_type: str) -> ExtractedDocument:
    return ExtractedDocument([PageText(n, "x") for n in range(1, 302)])


async def test_a_library_document_is_never_cut(tmp_path):
    h, queue = harness(tmp_path, invented_pdf(1), library_parse=_too_long)
    await run_once(h.deps)
    assert queue.failed == [("lj1", "too_large", None)] and queue.rows == []


def _slow(data: bytes, content_type: str) -> ExtractedDocument:
    time.sleep(30)
    return ExtractedDocument([PageText(1, "never")])


async def test_job_time_limit(tmp_path):
    assert LIBRARY_JOB_TIMEOUT_S == 3600
    h, queue = harness(tmp_path, invented_pdf(1), library_parse=_slow, library_timeout_s=0.5)
    assert h.deps.parse_timeout_s == 60  # private limits untouched
    start = time.monotonic()
    await run_once(h.deps)
    assert time.monotonic() - start < 10
    assert queue.failed == [("lj1", "parse_timeout", None)]


@pytest.mark.parametrize(
    ("kind", "code", "retryable"),
    [
        ("unreadable", "unreadable", False),
        ("timeout", "parse_timeout", False),
        ("ocr_timeout", "ocr_timeout", True),
        ("ocr_unavailable", "ocr_unavailable", True),
        ("error", "ingest_error", True),
    ],
)
def test_child_outcomes_become_library_errors(kind, code, retryable):
    with pytest.raises(LibraryExtractError) as raised:
        extracted_or_raise("lj1", ParseOutcome(kind))
    assert (raised.value.code, raised.value.retryable) == (code, retryable)


def _boom(data: bytes, content_type: str) -> ExtractedDocument:
    raise RuntimeError(SECRET)


async def test_crash_is_retried_and_not_logged(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    now = datetime(2030, 1, 1, tzinfo=UTC)
    h, queue = harness(tmp_path, invented_pdf(1), library_parse=_boom, now=lambda: now)
    await run_once(h.deps)
    assert queue.failed == [("lj1", "ingest_error", now + timedelta(minutes=5))]
    assert SECRET not in caplog.text


async def test_queue_errors_do_not_stop_the_worker(tmp_path, caplog):
    h, queue = harness(tmp_path, invented_pdf(1))

    async def lost(job_id: str, worker_id: str) -> None:
        raise RuntimeError(SECRET)

    queue.complete = lost  # type: ignore[method-assign]
    assert await run_once(h.deps) is True
    assert "error_class=RuntimeError" in caplog.text and SECRET not in caplog.text

    async def bad_claim(worker_id: str) -> None:
        raise RuntimeError("db down")

    queue.claim = bad_claim  # type: ignore[method-assign]
    assert await run_once(h.deps) is False


async def test_library_embedding_yields_to_chat(tmp_path):
    seen: list[str] = []

    class Probe:
        async def busy(self) -> bool:
            seen.append("probe")
            return len(seen) == 1

    class Gateway(FakeGateway):
        async def embed(self, texts: list[str]) -> list[list[float]]:
            seen.append("embed")
            return await super().embed(texts)

    async def no_sleep(seconds: float) -> None:
        await asyncio.sleep(0)

    h, queue = harness(
        tmp_path, invented_pdf(2), gateway=Gateway([{}], dim=8), gpu_probe=Probe(), sleep=no_sleep
    )
    await run_once(h.deps)
    assert queue.done == ["lj1"] and seen[:3] == ["probe", "probe", "embed"]


def test_sweep_leaves_a_running_library_job_alone(tmp_path):
    ages = {
        f"{JOB_DIR_PREFIX}old": 25 * 60,
        f"{LIBRARY_JOB_DIR_PREFIX}running": 55 * 60,
        f"{LIBRARY_JOB_DIR_PREFIX}dead": 75 * 60,
    }
    for name, age in ages.items():
        (tmp_path / name).mkdir()
        os.utime(tmp_path / name, (time.time() - age, time.time() - age))
    sweep_job_dirs(str(tmp_path))
    assert [p.name for p in tmp_path.iterdir()] == [f"{LIBRARY_JOB_DIR_PREFIX}running"]


def test_child_does_not_load_orchestration_or_the_database():
    # it would slow every job's start (private ones too) and widen what hostile input can reach
    out = parse_isolated(b"x", "application/pdf", parse=loaded_modules)
    assert out.doc is not None
    loaded = set(out.doc.pages[0].text.split())
    assert "guidance_worker.loop" in loaded
    assert loaded.isdisjoint({"guidance_orchestration", "guidance_db", "sqlalchemy"})


async def test_time_limit_covers_embedding_too(tmp_path, monkeypatch):
    # parsing plus embedding must end before the queue's 90 minute lock expires
    ticks = iter([0.0])
    monkeypatch.setattr("guidance_worker.library.monotonic", lambda: next(ticks, 3601.0))
    h, queue = harness(tmp_path, invented_pdf(1))
    await run_once(h.deps)
    assert [(job, code) for job, code, _ in queue.failed] == [("lj1", "embed_failed")]
    assert queue.rows == [] and h.gateway.embed_calls == []
