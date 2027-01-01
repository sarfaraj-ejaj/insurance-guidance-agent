"""Library ingestion (Slice 9, D8): file -> clauses -> embeddings -> staged passages.

Run by the worker. Parsing is injected, so it happens in the worker's limited child with
``LIBRARY_LIMITS``. Nothing here publishes: the job only stages passages for a preparer.

Never log document text: job id, version id, counts and error codes only.
"""

import asyncio
import hashlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from guidance_core import get_logger
from guidance_ingestion import (
    LIBRARY_LIMITS,
    ExtractedDocument,
    OcrTimeout,
    OcrUnavailable,
    PageText,
    UnreadableDocument,
    mostly_devanagari,
)
from guidance_knowledge import regulation_passage_ids, segment_regulation
from guidance_llm import GatewayError, ModelGateway

log = get_logger("guidance_orchestration")

MAX_ATTEMPTS = 3
EMBED_BATCH = 32
RETRY_DELAY = timedelta(minutes=5)  # times the attempt number
# Used in passage ids when the claimed job does not name its document.
ID_PREFIX = "lib"


class LibraryExtractError(Exception):
    """A parse failure reported by the worker's child process. ``code`` is ``[a-z0-9_]``."""

    def __init__(self, code: str, *, retryable: bool) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class LibraryQueue(Protocol):
    """``guidance_db.library_store.PgLibraryJobQueue``."""

    async def add_passages(
        self, job_id: str, worker_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None: ...

    async def complete(self, job_id: str, worker_id: str) -> None: ...

    async def fail(
        self, job_id: str, worker_id: str, error_code: str, retry_at: datetime | None = None
    ) -> None: ...


@dataclass(frozen=True)
class IngestResult:
    ok: bool
    error_code: str | None = None
    retry_at: datetime | None = None
    passages: int = 0
    excluded: int = 0


def unpublishable_page(page: PageText) -> bool:
    """A page whose text must not be published: none read, or a script we cannot serve."""
    return (
        not page.text.strip()
        or "unsupported_script" in page.reasons
        or mostly_devanagari(page.text)
    )


def library_rows(
    doc: ExtractedDocument, *, document_id: str, version_id: str
) -> list[dict[str, Any]]:
    """Staged passage rows (no embeddings), in page order.

    Excluded pages are segmented apart so they cannot change the numbering of the others. A page
    with no text still gets one empty excluded row, so the approver sees that it was left out.
    """
    by_number = {p.number: p for p in doc.pages}
    excluded = {p.number for p in doc.pages if unpublishable_page(p)}
    clauses = []
    for keep in (False, True):
        clauses += segment_regulation(
            [(p.number, p.text) for p in doc.pages if (p.number in excluded) is not keep]
        )
    clauses.sort(key=lambda c: c.page)  # stable: order inside a page is kept
    ids = regulation_passage_ids(document_id, version_id, clauses)
    found = {c.page for c in clauses}
    entries: list[tuple[int, str, str | None, str | None, str]] = [
        (c.page, pid, c.clause_ref, c.heading, c.text) for pid, c in zip(ids, clauses, strict=True)
    ]
    entries += [
        (n, f"{document_id}.{version_id}.p{n}.0", None, None, "")
        for n in by_number
        if n not in found
    ]
    entries.sort(key=lambda e: e[0])
    return [
        {
            "id": pid,
            "clause_ref": ref,
            "page": number,
            "heading": heading,
            "text": text,
            "text_source": by_number[number].source.value,
            "quality": by_number[number].quality.value,
            "included": number not in excluded,
            "amendment_pending": False,
            "embedding": None,
        }
        for number, pid, ref, heading, text in entries
    ]


async def _embed(gateway: ModelGateway, rows: list[dict[str, Any]]) -> None:
    todo = [r for r in rows if r["text"].strip()]
    for start in range(0, len(todo), EMBED_BATCH):
        batch = todo[start : start + EMBED_BATCH]
        vectors = await gateway.embed([r["text"] for r in batch])
        if len(vectors) != len(batch):
            raise GatewayError("embedding count mismatch")
        for row, vector in zip(batch, vectors, strict=True):
            row["embedding"] = list(vector)


async def ingest_library_job(
    job: Mapping[str, Any],
    *,
    worker_id: str,
    queue: LibraryQueue,
    read_file: Callable[[str], bytes],
    parse: Callable[[bytes], Awaitable[ExtractedDocument]],
    gateway: ModelGateway,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> IngestResult:
    """Run one claimed job (``PgLibraryJobQueue.claim``) to ``complete`` or ``fail``.

    ``parse`` must apply ``LIBRARY_LIMITS``; it may raise the ingestion errors or
    ``LibraryExtractError``. Errors of ``queue`` itself (a lost lock) are not caught.
    """
    job_id, attempts = str(job["id"]), int(job["attempts"])
    version_id = str(job["version_id"])

    async def failed(code: str, *, retryable: bool) -> IngestResult:
        retry_at = None
        if retryable and attempts < MAX_ATTEMPTS:
            retry_at = clock() + RETRY_DELAY * attempts
        await queue.fail(job_id, worker_id, code, retry_at)
        log.warning(
            "library_job_failed",
            extra={"job_id": job_id, "version_id": version_id, "code": code},
        )
        return IngestResult(False, code, retry_at)

    if attempts > MAX_ATTEMPTS:  # reclaimed after a crash, again and again
        return await failed("too_many_attempts", retryable=False)
    try:
        data = await asyncio.to_thread(read_file, str(job["blob_key"]))
    except Exception:
        return await failed("file_unavailable", retryable=True)
    if hashlib.sha256(data).hexdigest() != job["file_sha256"]:
        return await failed("file_mismatch", retryable=False)
    if LIBRARY_LIMITS.max_bytes is not None and len(data) > LIBRARY_LIMITS.max_bytes:
        return await failed("too_large", retryable=False)
    try:
        doc = await parse(data)
    except LibraryExtractError as exc:
        return await failed(exc.code, retryable=exc.retryable)
    except UnreadableDocument:
        return await failed("unreadable", retryable=False)
    except OcrTimeout:
        return await failed("ocr_timeout", retryable=True)
    except OcrUnavailable:
        return await failed("ocr_unavailable", retryable=True)
    except Exception:
        return await failed("ingest_error", retryable=True)

    rows = library_rows(
        doc, document_id=str(job.get("document_id") or ID_PREFIX), version_id=version_id
    )
    if not any(r["text"].strip() for r in rows):
        return await failed("no_text", retryable=False)
    try:
        await _embed(gateway, rows)
    except GatewayError:
        return await failed("embed_failed", retryable=True)
    await queue.add_passages(job_id, worker_id, rows)
    await queue.complete(job_id, worker_id)
    excluded = sum(not r["included"] for r in rows)
    log.info(
        "library_job_done",
        extra={
            "job_id": job_id,
            "version_id": version_id,
            "passages": len(rows),
            "excluded": excluded,
        },
    )
    return IngestResult(True, passages=len(rows), excluded=excluded)
