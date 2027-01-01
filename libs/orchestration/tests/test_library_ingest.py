"""Library ingestion flow with fakes: invented regulator only."""

import hashlib
from datetime import UTC, datetime
from typing import Any

from guidance_domain import PageQuality, TextSource
from guidance_ingestion import ExtractedDocument, PageText, UnreadableDocument
from guidance_llm import FakeGateway, GatewayError
from guidance_orchestration.library_flow import LibraryExtractError, ingest_library_job

DATA = b"%PDF-1.7 invented"
HINDI = "बीमा नियम दावा " * 10
ENGLISH = "4. Claims\n4.1 The insurer of the Fictional Insurance Authority is to reply."
NOW = datetime(2044, 1, 1, tzinfo=UTC)


class Queue:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.done = False
        self.failed: list[tuple[str, datetime | None]] = []

    async def add_passages(self, job_id: str, worker_id: str, rows: Any) -> None:
        self.rows = list(rows)

    async def complete(self, job_id: str, worker_id: str) -> None:
        self.done = True

    async def fail(
        self, job_id: str, worker_id: str, error_code: str, retry_at: datetime | None = None
    ) -> None:
        self.failed.append((error_code, retry_at))


def job(**kw: Any) -> dict[str, Any]:
    return {
        "id": "job1",
        "version_id": "ver1",
        "attempts": 1,
        "blob_key": "k",
        "file_sha256": hashlib.sha256(DATA).hexdigest(),
    } | kw


async def run(doc: ExtractedDocument | Exception, queue: Queue, gateway: Any = None, **kw: Any):  # noqa: ANN201
    async def parse(data: bytes) -> ExtractedDocument:
        if isinstance(doc, Exception):
            raise doc
        return doc

    return await ingest_library_job(
        job(**kw),
        worker_id="w1",
        queue=queue,
        read_file=lambda key: DATA,
        parse=parse,
        gateway=gateway or FakeGateway(),
        clock=lambda: NOW,
    )


async def test_rows_are_staged_and_job_completed() -> None:
    q = Queue()
    result = await run(ExtractedDocument([PageText(1, ENGLISH)]), q)
    assert result.ok and q.done and not q.failed
    assert all(r["included"] and r["embedding"] for r in q.rows)
    assert q.rows[-1]["clause_ref"] == "4.1" and q.rows[-1]["page"] == 1
    assert q.rows[-1]["id"].startswith("lib.ver1.")


async def test_document_id_is_used_when_the_job_has_it() -> None:
    q = Queue()
    await run(ExtractedDocument([PageText(1, ENGLISH)]), q, document_id="claims-rules")
    assert q.rows[0]["id"].startswith("claims-rules.ver1.")


async def test_devanagari_and_unsupported_pages_are_excluded_but_visible() -> None:
    q = Queue()
    pages = [
        PageText(1, ENGLISH),
        PageText(2, HINDI),
        PageText(
            3,
            "",
            source=TextSource.ocr,
            quality=PageQuality.unreadable,
            reasons=("unsupported_script",),
        ),
    ]
    await run(ExtractedDocument(pages), q)
    by_page: dict[int, set[bool]] = {}
    for r in q.rows:
        by_page.setdefault(r["page"], set()).add(r["included"])
    assert by_page == {1: {True}, 2: {False}, 3: {False}}
    assert [r["page"] for r in q.rows] == sorted(r["page"] for r in q.rows)
    third = q.rows[-1]
    assert third["text"] == "" and third["embedding"] is None and third["text_source"] == "ocr"


async def test_changed_file_fails_for_good() -> None:
    q = Queue()
    result = await run(ExtractedDocument([PageText(1, ENGLISH)]), q, file_sha256="0" * 64)
    assert not result.ok and q.failed == [("file_mismatch", None)] and not q.done


async def test_unreadable_is_final_and_no_text_is_final() -> None:
    q = Queue()
    await run(UnreadableDocument("x"), q)
    await run(ExtractedDocument([PageText(1, "")]), q)
    assert q.failed == [("unreadable", None), ("no_text", None)]


async def test_temporary_failures_retry_until_attempts_run_out() -> None:
    class Down(FakeGateway):
        async def embed(self, texts: list[str]) -> list[list[float]]:
            raise GatewayError("down")

    q = Queue()
    doc = ExtractedDocument([PageText(1, ENGLISH)])
    await run(doc, q, Down())
    await run(LibraryExtractError("ocr_timeout", retryable=True), q, attempts=3)
    await run(doc, q, attempts=4)
    assert q.failed[0][0] == "embed_failed" and q.failed[0][1] is not None
    assert q.failed[0][1] > NOW
    assert q.failed[1:] == [("ocr_timeout", None), ("too_many_attempts", None)]
