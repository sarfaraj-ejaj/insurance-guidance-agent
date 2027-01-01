"""Worker loop and per-job pipeline.

Library (regulatory) jobs are taken only when no private document is queued; see ``library``.

Privacy: logs carry job id, document id, status, counts, durations and error codes only. Never
document text, field values, quotes, filenames, user ids or exception messages (class name only).

Retry policy: transient failures (embedding/model, database, blob I/O, missing OCR engine) are
requeued with exponential backoff (``BACKOFF_BASE_S * 2**(attempt-1)``, capped), up to
``MAX_ATTEMPTS`` claims; then the document is ``failed``. Permanent failures fail at once. A job
claimed more often than that (its worker died) is failed without being processed. A deleted
document or missing blob completes the job quietly.

``needs_review``: ``low_quality_scan`` or ``unsupported_language`` (no page could be read),
``no_text_extracted``. ``failed``: ``unreadable_document``, ``parse_timeout``, ``ocr_timeout``,
``ocr_unavailable``, ``too_many_attempts``, ``blob_unavailable``, ``database_error``,
``embedding_failed``, ``embedding_dimension_mismatch``, ``internal_error``.
"""

import asyncio
import contextlib
import logging
import os
import shutil
import signal
import socket
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from guidance_core import NotFoundError, get_settings
from guidance_documents import BlobStore, DocStatus, LocalBlobStore
from guidance_domain import PageQuality, TextSource
from guidance_ingestion import (
    FIELD_NAMES,
    ExtractedDocument,
    OcrEngine,
    extract_fields,
    segment_clauses,
)
from guidance_llm import ModelGateway, create_gateway

from guidance_worker.isolation import (
    DOCUMENT_BUDGET_S,
    JOB_DIR_PREFIX,
    LIBRARY_JOB_DIR_PREFIX,
    PARSE_TIMEOUT_S,
    ParseFn,
    ParseOutcome,
    parse_isolated,
)
from guidance_worker.library import LIBRARY_JOB_TIMEOUT_S, LibraryJobQueue, process_library_job

log = logging.getLogger("guidance_worker")

MAX_ATTEMPTS = 3
BACKOFF_BASE_S = 30.0
BACKOFF_CAP_S = 600.0
EMBED_BATCH = 16
BUSY_POLL_S = 1.0  # sleep between "is a chat request running?" checks
BUSY_WAIT_MAX_S = 120.0  # ingestion never waits longer than this per model call (no starvation)
EMBED_DIM = 1024  # bge-m3; must equal private_passage.embedding vector(1024)
MAX_EMBED_CHARS = 6000  # clause text sent to the embedder (stored text is not truncated)
STALE_DIR_S = 20 * 60.0  # older job directories belong to a worker that died
LIBRARY_STALE_DIR_S = LIBRARY_JOB_TIMEOUT_S + 10 * 60.0


class DocumentStoreLike(Protocol):
    async def get(self, user_id: str, doc_id: str) -> dict[str, Any] | None: ...
    async def set_status(
        self, user_id: str, doc_id: str, status: str, error_code: str | None = None
    ) -> bool: ...
    async def save_fields(
        self, user_id: str, doc_id: str, fields: Sequence[Mapping[str, Any]]
    ) -> None: ...
    async def get_fields(self, user_id: str, doc_id: str) -> list[dict[str, Any]]: ...
    async def replace_pages(
        self, user_id: str, doc_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None: ...


class JobQueueLike(Protocol):
    async def claim(self, worker_id: str) -> dict[str, Any] | None: ...
    async def complete(self, job_id: str) -> None: ...
    async def fail(self, job_id: str, error_code: str, retry_at: Any = None) -> None: ...


class PassageStoreLike(Protocol):
    async def replace_document(
        self, user_id: str, doc_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None: ...


class GpuBusyProbe(Protocol):
    """Says whether a user's chat request is using the GPU right now.

    The real probe (Ollama ``GET /api/ps``) must live in ``libs/llm_gateway``: only that package
    may call model endpoints. Until it provides one the worker uses ``NeverBusy``.
    """

    async def busy(self) -> bool: ...


class NeverBusy:
    async def busy(self) -> bool:
        return False


@dataclass
class Deps:
    queue: JobQueueLike
    documents: DocumentStoreLike
    passages: PassageStoreLike
    blobs: BlobStore
    gateway: ModelGateway
    worker_id: str = field(default_factory=lambda: f"{socket.gethostname()}-{os.getpid()}")
    parse_timeout_s: float = PARSE_TIMEOUT_S
    document_budget_s: float = DOCUMENT_BUDGET_S  # once OCR is needed
    parse: ParseFn | None = None  # None: guidance_ingestion.extract_text with OCR
    ocr: OcrEngine | None = None  # None: TesseractOcr in the job's temporary directory
    temp_root: str | None = None  # where job directories go; None: the system default
    embedding_dim: int = EMBED_DIM
    max_attempts: int = MAX_ATTEMPTS
    embed_batch: int = EMBED_BATCH
    gpu_probe: GpuBusyProbe = field(default_factory=NeverBusy)
    busy_poll_s: float = BUSY_POLL_S
    busy_wait_max_s: float = BUSY_WAIT_MAX_S
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    waited_s: float = 0.0  # total yielded time for the job in progress (reset per job)
    now: Callable[[], datetime] = field(default_factory=lambda: lambda: datetime.now(UTC))
    library_queue: LibraryJobQueue | None = None  # None: private documents only
    library_parse: ParseFn | None = None  # None: extract_text with OCR and LIBRARY_LIMITS
    library_timeout_s: float = LIBRARY_JOB_TIMEOUT_S


class _Done(Exception):
    """Job finished (any terminal state); carries nothing."""


class _Quiet(Exception):
    """Document or blob is gone (user deleted it): complete the job, change nothing."""


class _Fail(Exception):
    def __init__(self, code: str, *, transient: bool) -> None:
        super().__init__(code)
        self.code = code
        self.transient = transient


def backoff_seconds(attempts: int) -> float:
    return min(BACKOFF_BASE_S * 2 ** max(attempts - 1, 0), BACKOFF_CAP_S)


def build_deps() -> Deps:
    from guidance_db import PgDocumentStore, PgJobQueue, PgPrivatePassageStore, worker_engine
    from guidance_db.library_store import PgLibraryJobQueue

    engine = worker_engine()
    return Deps(
        queue=PgJobQueue(engine),
        documents=PgDocumentStore(engine),
        passages=PgPrivatePassageStore(engine),
        blobs=LocalBlobStore(Path(get_settings().blob_dir)),
        gateway=create_gateway(),
        library_queue=PgLibraryJobQueue(engine),
    )


async def wait_while_busy(deps: Deps) -> float:
    """Yield to a chat request: sleep while the probe says busy, at most ``busy_wait_max_s``.

    Returns the seconds waited. A failing probe counts as idle (ingestion must not stall).
    """
    waited = 0.0
    while waited < deps.busy_wait_max_s:
        try:
            if not await deps.gpu_probe.busy():
                break
        except Exception:
            break
        await deps.sleep(deps.busy_poll_s)
        waited += deps.busy_poll_s
    deps.waited_s += waited
    return waited


async def _embed(deps: Deps, texts: list[str]) -> list[list[float]]:
    out: list[list[float]] = []
    size = max(deps.embed_batch, 1)
    for i in range(0, len(texts), size):
        batch = [t[:MAX_EMBED_CHARS] for t in texts[i : i + size]]
        await wait_while_busy(deps)
        try:
            vectors = await deps.gateway.embed(batch)
        except Exception as exc:
            raise _Fail("embedding_failed", transient=True) from exc
        if len(vectors) != len(batch):
            raise _Fail("embedding_failed", transient=True)
        if any(len(v) != deps.embedding_dim for v in vectors):
            raise _Fail("embedding_dimension_mismatch", transient=False)
        out.extend(vectors)
    return out


async def _store(deps: Deps, user: str, doc_id: str, coro: Any) -> Any:
    """Run a store call; a vanished document is quiet, any other error is a transient db error."""
    try:
        return await coro
    except LookupError as exc:
        raise _Quiet from exc
    except Exception as exc:
        raise _Fail("database_error", transient=True) from exc


def _checked(job: dict[str, Any], outcome: ParseOutcome) -> ExtractedDocument:
    if outcome.kind == "timeout":
        raise _Fail("parse_timeout", transient=False)
    if outcome.kind == "ocr_timeout":
        raise _Fail("ocr_timeout", transient=False)
    if outcome.kind == "ocr_unavailable":
        raise _Fail("ocr_unavailable", transient=True)
    if outcome.kind == "unreadable":
        raise _Fail("unreadable_document", transient=False)
    if outcome.kind != "ok" or outcome.doc is None:
        log.warning("parse_error job=%s error_class=%s", job["id"], outcome.error_class)
        raise _Fail("internal_error", transient=False)
    return outcome.doc


def _page_rows(doc: ExtractedDocument, engine: str | None) -> list[dict[str, Any]]:
    return [
        {
            "page": p.number,
            "text_source": p.source,
            "quality": p.quality,
            "confidence": p.confidence,
            "reasons": list(p.reasons),
            "engine": engine if p.source is TextSource.ocr else None,
        }
        for p in doc.pages
    ]


async def _nothing_to_index(deps: Deps, user: str, doc_id: str, code: str) -> str:
    """Nothing usable was read: drop what an earlier run stored (confirmations stay)."""
    await _store(deps, user, doc_id, deps.passages.replace_document(user, doc_id, []))
    if await _store(deps, user, doc_id, deps.documents.get_fields(user, doc_id)):
        blank = [{"name": n, "value": None, "page": None, "quote": None} for n in FIELD_NAMES]
        await _store(deps, user, doc_id, deps.documents.save_fields(user, doc_id, blank))
    await _store(
        deps, user, doc_id, deps.documents.set_status(user, doc_id, DocStatus.NEEDS_REVIEW, code)
    )
    return DocStatus.NEEDS_REVIEW


async def _pipeline(job: dict[str, Any], deps: Deps) -> str:
    """Returns the final document status; raises _Quiet / _Fail."""
    user, doc_id = job["owner_user_id"], job["document_id"]
    doc = await _store(deps, user, doc_id, deps.documents.get(user, doc_id))
    if doc is None:
        raise _Quiet
    if not await _store(
        deps, user, doc_id, deps.documents.set_status(user, doc_id, DocStatus.PROCESSING)
    ):
        raise _Quiet

    try:
        data = await asyncio.to_thread(deps.blobs.get, doc["blob_key"])
    except NotFoundError as exc:
        raise _Quiet from exc
    except Exception as exc:
        raise _Fail("blob_unavailable", transient=True) from exc

    outcome = await asyncio.to_thread(
        parse_isolated,
        data,
        doc["content_type"],
        timeout_s=deps.parse_timeout_s,
        budget_s=deps.document_budget_s,
        parse=deps.parse,
        ocr=deps.ocr,
        temp_root=deps.temp_root,
    )
    parsed = _checked(job, outcome)
    pages = _page_rows(parsed, outcome.engine)
    await _store(deps, user, doc_id, deps.documents.replace_pages(user, doc_id, pages))
    for p in parsed.pages:
        if p.source is TextSource.ocr:
            log.info(
                "page_read document=%s page=%d quality=%s confidence=%s reasons=%s",
                doc_id,
                p.number,
                p.quality,
                None if p.confidence is None else round(p.confidence),
                ",".join(p.reasons),
            )

    # unreadable pages are recorded above but never indexed, quoted or sent to a model
    readable = [p for p in parsed.pages if p.quality is not PageQuality.unreadable]
    if parsed.pages and not readable:
        foreign = any("unsupported_script" in p.reasons for p in parsed.pages)
        code = "unsupported_language" if foreign else "low_quality_scan"
        return await _nothing_to_index(deps, user, doc_id, code)
    usable = ExtractedDocument(readable)

    clauses = [c for c in segment_clauses(usable) if c.text.strip()]
    if not clauses:
        return await _nothing_to_index(deps, user, doc_id, "no_text_extracted")

    # extract_fields never raises and never guesses: failures yield all-None fields.
    await wait_while_busy(deps)
    extract_start = time.monotonic()
    results = await extract_fields(usable, deps.gateway)
    extract_s = time.monotonic() - extract_start
    vectors = await _embed(deps, [c.text for c in clauses])

    by_page = {p.number: p for p in readable}
    rows = [
        {
            "id": f"{doc_id}:{c.id}",
            "page": c.page,
            "heading": c.heading,
            "text": c.text,
            "embedding": v,
            "text_source": by_page[c.page].source,
            "quality": by_page[c.page].quality,
        }
        for c, v in zip(clauses, vectors, strict=True)
    ]
    await _store(deps, user, doc_id, deps.passages.replace_document(user, doc_id, rows))
    by_name = {r.name: r for r in results}
    fields = [
        {
            "name": n,
            "value": r.value,
            "page": r.page,
            "quote": r.quote,
            "text_source": r.read_by,
            "confidence": r.confidence,
            "bbox": r.bbox,
        }
        for n in FIELD_NAMES
        if (r := by_name.get(n)) is not None
    ]
    await _store(deps, user, doc_id, deps.documents.save_fields(user, doc_id, fields))
    await _store(deps, user, doc_id, deps.documents.set_status(user, doc_id, DocStatus.READY))
    log.info(
        "ingest_done job=%s document=%s passages=%d fields_found=%d truncated=%s"
        " extract_s=%.1f waited_s=%.1f",
        job["id"],
        doc_id,
        len(rows),
        sum(1 for f in fields if f["value"] is not None),
        outcome.truncated,
        extract_s,
        deps.waited_s,
    )
    return DocStatus.READY


async def _finish_failed(job: dict[str, Any], deps: Deps, code: str) -> None:
    user, doc_id = job["owner_user_id"], job["document_id"]
    with contextlib.suppress(Exception):
        await deps.documents.set_status(user, doc_id, DocStatus.FAILED, code)
    await deps.queue.fail(job["id"], code)


async def process_job(job: dict[str, Any], deps: Deps) -> None:
    """Process one claimed job to a terminal queue state. Never raises (except cancellation)."""
    start = time.monotonic()
    job_id, doc_id = job.get("id"), str(job.get("document_id"))
    status = "unknown"
    deps.waited_s = 0.0
    try:
        try:
            if int(job.get("attempts") or 1) > deps.max_attempts:
                # reclaimed after its worker died: running it again could kill this one too
                raise _Fail("too_many_attempts", transient=False)
            status = await _pipeline(job, deps)
            await deps.queue.complete(job["id"])
        except _Quiet:
            status = "document_gone"
            await deps.queue.complete(job["id"])
        except _Fail as fail:
            attempts = int(job.get("attempts") or 1)
            if fail.transient and attempts < deps.max_attempts:
                status = "retry"
                retry_at = deps.now() + timedelta(seconds=backoff_seconds(attempts))
                with contextlib.suppress(Exception):
                    await deps.documents.set_status(
                        job["owner_user_id"], doc_id, DocStatus.QUEUED, None
                    )
                await deps.queue.fail(job["id"], fail.code, retry_at=retry_at)
            else:
                status = DocStatus.FAILED
                await _finish_failed(job, deps, fail.code)
        except Exception as exc:
            log.error("job_internal_error job=%s error_class=%s", job_id, type(exc).__name__)
            status = DocStatus.FAILED
            await _finish_failed(job, deps, "internal_error")
    except Exception as exc:  # even bookkeeping failed; the stale 'running' job is a known risk
        log.error("job_bookkeeping_error job=%s error_class=%s", job_id, type(exc).__name__)
    log.info(
        "job_finished job=%s document=%s outcome=%s attempts=%s duration_ms=%d",
        job_id,
        doc_id,
        status,
        job.get("attempts"),
        int((time.monotonic() - start) * 1000),
    )


async def _run_library_once(deps: Deps) -> bool:
    queue = deps.library_queue
    if queue is None:
        return False
    try:
        job = await queue.claim(deps.worker_id)
    except Exception as exc:
        log.error("library_claim_failed error_class=%s", type(exc).__name__)
        return False
    if job is None:
        return False
    deps.waited_s = 0.0
    await process_library_job(
        job,
        worker_id=deps.worker_id,
        queue=queue,
        blobs=deps.blobs,
        gateway=deps.gateway,
        wait=lambda: wait_while_busy(deps),
        clock=deps.now,
        timeout_s=deps.library_timeout_s,
        parse=deps.library_parse,
        ocr=deps.ocr,
        temp_root=deps.temp_root,
    )
    return True


async def run_once(deps: Deps) -> bool:
    """Claim and process one job, private documents first.

    False when idle (or the queue is unreachable).
    """
    try:
        job = await deps.queue.claim(deps.worker_id)
    except Exception as exc:
        log.error("claim_failed error_class=%s", type(exc).__name__)
        return False
    if job is None:
        return await _run_library_once(deps)
    await process_job(job, deps)
    return True


def sweep_job_dirs(temp_root: str | None = None) -> None:
    """Remove job directories (they hold page images) left behind by a killed worker."""
    now = time.time()
    for path in Path(temp_root or tempfile.gettempdir()).glob(f"{JOB_DIR_PREFIX}*"):
        with contextlib.suppress(OSError):
            library = path.name.startswith(LIBRARY_JOB_DIR_PREFIX)
            if path.stat().st_mtime < now - (LIBRARY_STALE_DIR_S if library else STALE_DIR_S):
                shutil.rmtree(path, ignore_errors=True)


async def run_forever(
    deps: Deps, poll_seconds: float = 2.0, stop_event: asyncio.Event | None = None
) -> None:
    """Loop until ``stop_event`` is set (SIGTERM/SIGINT set it); the current job always finishes."""
    stop = stop_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
    sweep_job_dirs(deps.temp_root)
    log.info("worker_started worker=%s", deps.worker_id)
    try:
        while not stop.is_set():
            if await run_once(deps):
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        log.info("worker_stopped worker=%s", deps.worker_id)


__all__ = [
    "Deps",
    "GpuBusyProbe",
    "NeverBusy",
    "build_deps",
    "process_job",
    "run_forever",
    "run_once",
    "wait_while_busy",
]
