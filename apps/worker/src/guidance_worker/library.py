"""Library ingestion jobs (Slice 9, D8): the limited child parses, orchestration does the rest.

Differences from a private document: ``LIBRARY_LIMITS``, a 60 minute job limit and no cut text.
Logs carry job ids, codes and error class names only.

``guidance_orchestration`` is imported inside functions: the parsing child imports this package,
and must not load (or wait for) orchestration and the database libraries.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol

from guidance_documents import BlobStore
from guidance_ingestion import LIBRARY_LIMITS, ExtractedDocument, OcrEngine
from guidance_llm import Completion, GatewayError, ModelGateway

from guidance_worker.isolation import ParseFn, ParseOutcome, parse_isolated

if TYPE_CHECKING:
    from guidance_orchestration.library_flow import LibraryQueue

log = logging.getLogger("guidance_worker")

# Whole job (parsing and embedding). Below the stale-job reclaim time (90 min, library_claim_job).
LIBRARY_JOB_TIMEOUT_S = 3600.0


class LibraryJobQueue(Protocol):
    """``guidance_db.library_store.PgLibraryJobQueue``."""

    async def claim(self, worker_id: str) -> dict[str, Any] | None: ...

    async def add_passages(
        self, job_id: str, worker_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None: ...

    async def complete(self, job_id: str, worker_id: str) -> None: ...

    async def fail(
        self, job_id: str, worker_id: str, error_code: str, retry_at: datetime | None = None
    ) -> None: ...


class _YieldingGateway:
    """Before every embedding batch: wait for a running chat request, then check the job limit."""

    def __init__(
        self, gateway: ModelGateway, wait: Callable[[], Awaitable[object]], deadline: float
    ) -> None:
        self._gateway = gateway
        self._wait = wait
        self._deadline = deadline

    async def complete(self, *args: Any, **kwargs: Any) -> Completion:
        return await self._gateway.complete(*args, **kwargs)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        await self._wait()
        if monotonic() > self._deadline:
            raise GatewayError("library job time limit")
        return await self._gateway.embed(texts)


# child outcome -> (error code, worth another attempt)
_OUTCOME_ERRORS = {
    "unreadable": ("unreadable", False),
    "timeout": ("parse_timeout", False),
    "ocr_timeout": ("ocr_timeout", True),
    "ocr_unavailable": ("ocr_unavailable", True),
}


def extracted_or_raise(job_id: str, outcome: ParseOutcome) -> ExtractedDocument:
    from guidance_orchestration.library_flow import LibraryExtractError

    if outcome.kind == "ok" and outcome.doc is not None:
        if outcome.truncated:  # published text is never cut
            raise LibraryExtractError("too_large", retryable=False)
        return outcome.doc
    if outcome.kind not in _OUTCOME_ERRORS:
        log.warning("parse_error job=%s error_class=%s", job_id, outcome.error_class)
    code, retryable = _OUTCOME_ERRORS.get(outcome.kind, ("ingest_error", True))
    raise LibraryExtractError(code, retryable=retryable)


async def process_library_job(
    job: dict[str, Any],
    *,
    worker_id: str,
    queue: "LibraryQueue",
    blobs: BlobStore,
    gateway: ModelGateway,
    wait: Callable[[], Awaitable[object]],
    clock: Callable[[], datetime],
    timeout_s: float = LIBRARY_JOB_TIMEOUT_S,
    parse: ParseFn | None = None,
    ocr: OcrEngine | None = None,
    temp_root: str | None = None,
) -> None:
    """Run one claimed library job. Never raises (except cancellation)."""
    from guidance_orchestration.library_flow import ingest_library_job

    job_id = str(job.get("id"))

    deadline = monotonic() + timeout_s

    async def parse_in_child(data: bytes) -> ExtractedDocument:
        outcome = await asyncio.to_thread(
            parse_isolated,
            data,
            "application/pdf",
            timeout_s=timeout_s,
            budget_s=timeout_s,
            parse=parse,
            ocr=ocr,
            temp_root=temp_root,
            limits=LIBRARY_LIMITS,
        )
        return extracted_or_raise(job_id, outcome)

    try:
        await ingest_library_job(
            job,
            worker_id=worker_id,
            queue=queue,
            read_file=blobs.get,
            parse=parse_in_child,
            gateway=_YieldingGateway(gateway, wait, deadline),
            clock=clock,
        )
    except Exception as exc:  # a lost lock or database error: the job is reclaimed later
        log.error("library_job_error job=%s error_class=%s", job_id, type(exc).__name__)
