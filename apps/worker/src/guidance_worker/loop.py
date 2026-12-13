"""Worker loop and per-job pipeline.

Privacy: logs carry job id, document id, status, counts, durations and error codes only. Never
document text, field values, quotes, filenames, user ids or exception messages (class name only).

Retry policy: transient failures (embedding/model, database, blob I/O) are requeued with
exponential backoff (``BACKOFF_BASE_S * 2**(attempt-1)``, capped), up to ``MAX_ATTEMPTS`` claims;
then the document is ``failed``. Permanent failures fail at once. A deleted document or missing
blob completes the job quietly.
"""

import asyncio
import contextlib
import logging
import os
import signal
import socket
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from guidance_core import NotFoundError, get_settings
from guidance_documents import BlobStore, DocStatus, LocalBlobStore
from guidance_ingestion import FIELD_NAMES, extract_fields, segment_clauses
from guidance_llm import ModelGateway, create_gateway

from guidance_worker.isolation import PARSE_TIMEOUT_S, ParseFn, parse_isolated

log = logging.getLogger("guidance_worker")

MAX_ATTEMPTS = 3
BACKOFF_BASE_S = 30.0
BACKOFF_CAP_S = 600.0
EMBED_BATCH = 16
EMBED_DIM = 1024  # bge-m3; must equal private_passage.embedding vector(1024)
MAX_EMBED_CHARS = 6000  # clause text sent to the embedder (stored text is not truncated)


class DocumentStoreLike(Protocol):
    async def get(self, user_id: str, doc_id: str) -> dict[str, Any] | None: ...
    async def set_status(
        self, user_id: str, doc_id: str, status: str, error_code: str | None = None
    ) -> bool: ...
    async def save_fields(
        self, user_id: str, doc_id: str, fields: Sequence[Mapping[str, Any]]
    ) -> None: ...


class JobQueueLike(Protocol):
    async def claim(self, worker_id: str) -> dict[str, Any] | None: ...
    async def complete(self, job_id: str) -> None: ...
    async def fail(self, job_id: str, error_code: str, retry_at: Any = None) -> None: ...


class PassageStoreLike(Protocol):
    async def replace_document(
        self, user_id: str, doc_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None: ...


@dataclass
class Deps:
    queue: JobQueueLike
    documents: DocumentStoreLike
    passages: PassageStoreLike
    blobs: BlobStore
    gateway: ModelGateway
    worker_id: str = field(default_factory=lambda: f"{socket.gethostname()}-{os.getpid()}")
    parse_timeout_s: float = PARSE_TIMEOUT_S
    parse: ParseFn | None = None  # None: guidance_ingestion.extract_text
    parse_start_method: str | None = None  # tests may pass "fork"
    embedding_dim: int = EMBED_DIM
    max_attempts: int = MAX_ATTEMPTS
    now: Callable[[], datetime] = field(default_factory=lambda: lambda: datetime.now(UTC))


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

    engine = worker_engine()
    return Deps(
        queue=PgJobQueue(engine),
        documents=PgDocumentStore(engine),
        passages=PgPrivatePassageStore(engine),
        blobs=LocalBlobStore(Path(get_settings().blob_dir)),
        gateway=create_gateway(),
    )


async def _embed(deps: Deps, texts: list[str]) -> list[list[float]]:
    out: list[list[float]] = []
    for i in range(0, len(texts), EMBED_BATCH):
        batch = [t[:MAX_EMBED_CHARS] for t in texts[i : i + EMBED_BATCH]]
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

    kwargs: dict[str, Any] = {
        "timeout_s": deps.parse_timeout_s,
        "start_method": deps.parse_start_method,
    }
    if deps.parse is not None:
        kwargs["parse"] = deps.parse
    outcome = await asyncio.to_thread(parse_isolated, data, doc["content_type"], **kwargs)
    if outcome.kind == "no_text":
        await _store(
            deps,
            user,
            doc_id,
            deps.documents.set_status(user, doc_id, DocStatus.NEEDS_REVIEW, "ocr_not_supported"),
        )
        return DocStatus.NEEDS_REVIEW
    if outcome.kind == "timeout":
        raise _Fail("parse_timeout", transient=False)
    if outcome.kind == "unreadable":
        raise _Fail("unreadable_document", transient=False)
    if outcome.kind != "ok" or outcome.doc is None:
        log.warning("parse_error job=%s error_class=%s", job["id"], outcome.error_class)
        raise _Fail("internal_error", transient=False)

    clauses = [c for c in segment_clauses(outcome.doc) if c.text.strip()]
    if not clauses:
        await _store(
            deps,
            user,
            doc_id,
            deps.documents.set_status(user, doc_id, DocStatus.NEEDS_REVIEW, "no_text_extracted"),
        )
        return DocStatus.NEEDS_REVIEW

    # extract_fields never raises and never guesses: failures yield all-None fields.
    results = await extract_fields(outcome.doc, deps.gateway)
    vectors = await _embed(deps, [c.text for c in clauses])

    rows = [
        {
            "id": f"{doc_id}:{c.id}",
            "page": c.page,
            "heading": c.heading,
            "text": c.text,
            "embedding": v,
        }
        for c, v in zip(clauses, vectors, strict=True)
    ]
    await _store(deps, user, doc_id, deps.passages.replace_document(user, doc_id, rows))
    by_name = {r.name: r for r in results}
    fields = [
        {"name": n, "value": r.value, "page": r.page, "quote": r.quote}
        for n in FIELD_NAMES
        if (r := by_name.get(n)) is not None
    ]
    await _store(deps, user, doc_id, deps.documents.save_fields(user, doc_id, fields))
    await _store(deps, user, doc_id, deps.documents.set_status(user, doc_id, DocStatus.READY))
    log.info(
        "ingest_done job=%s document=%s passages=%d fields_found=%d truncated=%s",
        job["id"],
        doc_id,
        len(rows),
        sum(1 for f in fields if f["value"] is not None),
        outcome.truncated,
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
    try:
        try:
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


async def run_once(deps: Deps) -> bool:
    """Claim and process one job. False when idle (or the queue is unreachable)."""
    try:
        job = await deps.queue.claim(deps.worker_id)
    except Exception as exc:
        log.error("claim_failed error_class=%s", type(exc).__name__)
        return False
    if job is None:
        return False
    await process_job(job, deps)
    return True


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


__all__ = ["Deps", "build_deps", "process_job", "run_forever", "run_once"]
