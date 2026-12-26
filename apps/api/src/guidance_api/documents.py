"""Private document routes: upload, status, list, delete, field confirmation, reprocess.

Private app only.

Privacy: field values and quotes appear only in the responses of their owner; logs carry document
ids and sizes, never the user id, filenames or text. Another user's id is always a plain 404.
"""

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Protocol

from fastapi import APIRouter, Depends, Request, Response
from fastapi import Path as PathParam
from guidance_core import (
    GuidanceError,
    NotFoundError,
    ValidationError,
    get_logger,
    get_settings,
)
from guidance_db import JobAlreadyOpen, PgDocumentStore, PgJobQueue, VersionConflict
from guidance_db.session import get_engine
from guidance_documents import (
    BlobStore,
    DocKind,
    DocStatus,
    LocalBlobStore,
    UploadLimits,
    UploadRejected,
    validate_upload,
)
from pydantic import BaseModel

from guidance_api.deps import UserId
from guidance_api.field_values import (
    FIELD_NAMES,
    FieldOut,
    FieldRequest,
    HistoryOut,
    VersionOut,
    checked_value,
    field_out,
)

log = get_logger("guidance_api")

_DOC_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_FIELDS_VISIBLE = {DocStatus.READY, DocStatus.NEEDS_REVIEW}
UNAVAILABLE = "The document service is temporarily unavailable. Please try again later."
MAX_PAGE_TEXT_CHARS = 50_000  # one page is a few thousand; this only bounds a pathological one
MAX_PAGE_NUMBER = 100_000


class DocumentServiceUnavailableError(GuidanceError):
    code = "service_unavailable"
    status = 503


class DocumentConflictError(GuidanceError):
    status = 409


NOT_READY = "The document is not ready yet."
VERSION_CHANGED = "This field has changed since you read it. Load it again and retry."
JOB_OPEN = "This document is already being processed."


def _conflict_responses(**codes: str) -> dict[int | str, dict[str, Any]]:
    """OpenAPI 409 entry listing each code as a problem+json example (Slice 8, R9)."""
    examples = {
        code: {
            "summary": code,
            "value": {
                "type": f"urn:guidance:error:{code}",
                "title": code.replace("_", " ").capitalize(),
                "status": 409,
                "detail": detail,
                "instance": "/v1/documents/{id}",
                "request_id": "req_example",
            },
        }
        for code, detail in codes.items()
    }
    return {
        409: {
            "description": "Conflict. The `type` ends with the code: " + ", ".join(codes) + ".",
            "content": {"application/problem+json": {"examples": examples}},
        }
    }


Rows = list[dict[str, Any]]  # before the class: its `list` method shadows the builtin


class DocumentStoreLike(Protocol):
    async def create(self, user_id: str, doc: dict[str, Any]) -> dict[str, Any]: ...
    async def get(self, user_id: str, doc_id: str) -> dict[str, Any] | None: ...
    async def list(self, user_id: str) -> Rows: ...
    async def delete(self, user_id: str, doc_id: str) -> bool: ...
    async def set_status(
        self, user_id: str, doc_id: str, status: str, error_code: str | None = None
    ) -> bool: ...
    async def get_pages(self, user_id: str, doc_id: str) -> Rows: ...
    async def get_field_states(self, user_id: str, doc_id: str) -> Rows: ...
    async def add_confirmation(
        self,
        user_id: str,
        doc_id: str,
        name: str,
        action: str,
        value: str | None,
        expected_version: int,
    ) -> dict[str, Any]: ...
    async def get_history(self, user_id: str, doc_id: str, name: str) -> Rows: ...


class JobQueueLike(Protocol):
    async def enqueue(self, user_id: str, doc_id: str, *, mark_queued: bool = False) -> str: ...


@dataclass(frozen=True)
class DocumentDeps:
    store: DocumentStoreLike
    queue: JobQueueLike
    blobs: BlobStore
    limits: UploadLimits = field(default_factory=UploadLimits)


_deps_cache: list[DocumentDeps] = []


def _build_deps() -> DocumentDeps:
    engine = get_engine()  # app role, never the owner
    return DocumentDeps(
        PgDocumentStore(engine),
        PgJobQueue(engine),
        LocalBlobStore(Path(get_settings().blob_dir)),
    )


def get_document_deps() -> DocumentDeps:
    """Built on first request, never at import time. Tests override this dependency."""
    if not _deps_cache:
        try:
            _deps_cache.append(_build_deps())
        except Exception as exc:
            log.error("document_wiring_failure type=%s", type(exc).__name__)
            raise DocumentServiceUnavailableError(UNAVAILABLE) from None
    return _deps_cache[0]


Deps = Annotated[DocumentDeps, Depends(get_document_deps)]


class DocumentCreated(BaseModel):
    id: str
    status: str


class PageOut(BaseModel):
    page: int
    text_source: str
    quality: str
    reasons: list[str]


class DocumentDetail(BaseModel):
    id: str
    kind: str
    status: str
    content_type: str
    size_bytes: int
    page_count: int | None
    error_code: str | None
    created_at: datetime
    fields: list[FieldOut]
    pages: list[PageOut]


class DocumentSummary(BaseModel):
    id: str
    kind: str
    status: str
    created_at: datetime


class DocumentList(BaseModel):
    documents: list[DocumentSummary]


class PageTextOut(BaseModel):
    page: int
    text: str
    text_source: str
    quality: str
    truncated: bool = False  # True when `text` was cut at MAX_PAGE_TEXT_CHARS


def _not_found() -> NotFoundError:
    return NotFoundError("Document not found.")


def _check_id(doc_id: str) -> None:
    if _DOC_ID.fullmatch(doc_id) is None:
        raise _not_found()


async def _read_body(request: Request, max_bytes: int) -> bytes:
    """Stream the body, stopping at ``max_bytes + 1`` so oversize never buffers unbounded."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > max_bytes:
        raise UploadRejected("too_large")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        remaining = max_bytes + 1 - total
        chunks.append(chunk[:remaining])
        total += min(len(chunk), remaining)
        if total > max_bytes:
            break
    return b"".join(chunks)


def _declared_type(request: Request) -> str | None:
    value = request.headers.get("content-type")
    if value is None or value.split(";", 1)[0].strip().lower() == "application/octet-stream":
        return None  # generic binary says nothing; the magic bytes decide
    return value


router = APIRouter()


@router.post("/v1/documents", status_code=202, response_model=DocumentCreated)
async def upload_document(
    request: Request, kind: DocKind, user_id: UserId, deps: Deps
) -> DocumentCreated:
    data = await _read_body(request, deps.limits.max_bytes)
    validated = validate_upload(data, _declared_type(request), deps.limits)  # UploadRejected: 422
    blob_key = await asyncio.to_thread(deps.blobs.put, data)
    doc_id: str | None = None
    try:
        row = await deps.store.create(
            user_id,
            {
                "kind": str(kind),
                "content_type": validated.content_type,
                "size_bytes": validated.size_bytes,
                "page_count": validated.page_count,
                "sha256": validated.sha256,
                "blob_key": blob_key,
                "status": str(DocStatus.QUEUED),
            },
        )
        doc_id = str(row["id"])
        await deps.queue.enqueue(user_id, doc_id)
    except Exception as exc:
        log.error("document_upload_failure type=%s doc=%s", type(exc).__name__, doc_id)
        await _rollback(deps, user_id, doc_id, blob_key)
        raise DocumentServiceUnavailableError(UNAVAILABLE) from None
    log.info(
        "document_uploaded doc=%s size=%d pages=%d",
        doc_id,
        validated.size_bytes,
        validated.page_count,
    )
    return DocumentCreated(id=doc_id, status=str(DocStatus.QUEUED))


async def _rollback(deps: DocumentDeps, user_id: str, doc_id: str | None, blob_key: str) -> None:
    """Best effort, each step independent, so a failed step never leaves the others undone."""
    if doc_id is not None:
        try:
            await deps.store.delete(user_id, doc_id)  # cascades to any job
        except Exception as exc:
            log.error("document_rollback_row_failure type=%s doc=%s", type(exc).__name__, doc_id)
    try:
        await asyncio.to_thread(deps.blobs.delete, blob_key)
    except Exception as exc:
        log.error("document_rollback_blob_failure type=%s", type(exc).__name__)


@router.get("/v1/documents", response_model=DocumentList)
async def list_documents(user_id: UserId, deps: Deps) -> DocumentList:
    rows = await deps.store.list(user_id)
    return DocumentList(
        documents=[
            DocumentSummary(
                id=r["id"], kind=r["kind"], status=r["status"], created_at=r["created_at"]
            )
            for r in rows
        ]
    )


@router.get("/v1/documents/{doc_id}", response_model=DocumentDetail)
async def get_document(doc_id: str, user_id: UserId, deps: Deps) -> DocumentDetail:
    _check_id(doc_id)
    row = await deps.store.get(user_id, doc_id)
    if row is None:
        raise _not_found()
    fields: list[FieldOut] = []
    pages: list[PageOut] = []
    if row["status"] in _FIELDS_VISIBLE:
        fields = [field_out(f) for f in await deps.store.get_field_states(user_id, doc_id)]
        pages = [
            PageOut(
                page=p["page"],
                text_source=p["text_source"],
                quality=p["quality"],
                reasons=list(p["reasons"]),
            )
            for p in await deps.store.get_pages(user_id, doc_id)
        ]
    return DocumentDetail(
        id=row["id"],
        kind=row["kind"],
        status=row["status"],
        content_type=row["content_type"],
        size_bytes=row["size_bytes"],
        page_count=row["page_count"],
        error_code=row["error_code"],
        created_at=row["created_at"],
        fields=fields,
        pages=pages,
    )


@router.delete("/v1/documents/{doc_id}", status_code=204)
async def delete_document(doc_id: str, user_id: UserId, deps: Deps) -> None:
    _check_id(doc_id)
    row = await deps.store.get(user_id, doc_id)
    if row is None or not await deps.store.delete(user_id, doc_id):
        raise _not_found()
    try:
        await asyncio.to_thread(deps.blobs.delete, row["blob_key"])
    except Exception as exc:
        # The row is already gone; an orphan blob is unreachable but must be visible to ops.
        log.error("document_blob_delete_failure type=%s doc=%s", type(exc).__name__, doc_id)
    log.info("document_deleted doc=%s", doc_id)


async def _own_document(deps: DocumentDeps, user_id: str, doc_id: str) -> dict[str, Any]:
    _check_id(doc_id)
    row = await deps.store.get(user_id, doc_id)
    if row is None:
        raise _not_found()
    return row


def _version_conflict() -> DocumentConflictError:
    return DocumentConflictError(
        VERSION_CHANGED,
        code="version_conflict",
    )


@router.put(
    "/v1/documents/{doc_id}/fields/{name}",
    response_model=FieldOut,
    responses=_conflict_responses(version_conflict=VERSION_CHANGED, document_not_ready=NOT_READY),
)
async def set_field(
    doc_id: str, name: str, body: FieldRequest, user_id: UserId, deps: Deps
) -> FieldOut:
    row = await _own_document(deps, user_id, doc_id)
    if name not in FIELD_NAMES:
        raise _not_found()
    if row["status"] != DocStatus.READY:
        raise DocumentConflictError(NOT_READY, code="document_not_ready")
    states = await deps.store.get_field_states(user_id, doc_id)
    state = next((s for s in states if s["name"] == name), {})
    if body.expected_version != state.get("version", 0):
        raise _version_conflict()
    value = checked_value(name, body.action, body.value, state.get("read_value"))
    try:
        new = await deps.store.add_confirmation(
            user_id, doc_id, name, body.action.value, value, body.expected_version
        )
    except VersionConflict:
        raise _version_conflict() from None
    except LookupError:
        raise _not_found() from None
    except ValueError:
        raise ValidationError("The value was refused.", code="invalid_value") from None
    log.info(
        "document_field_set doc=%s field=%s action=%s version=%d",
        doc_id,
        name,
        body.action.value,
        new["version"],
    )
    return field_out(new)


@router.get("/v1/documents/{doc_id}/fields/{name}/history", response_model=HistoryOut)
async def field_history(doc_id: str, name: str, user_id: UserId, deps: Deps) -> HistoryOut:
    await _own_document(deps, user_id, doc_id)
    if name not in FIELD_NAMES:
        raise _not_found()
    rows = await deps.store.get_history(user_id, doc_id, name)
    return HistoryOut(name=name, versions=[VersionOut(**r) for r in rows])


@router.post(
    "/v1/documents/{doc_id}/reprocess",
    status_code=202,
    response_model=DocumentCreated,
    responses=_conflict_responses(job_open=JOB_OPEN),
)
async def reprocess_document(doc_id: str, user_id: UserId, deps: Deps) -> DocumentCreated:
    """Read the stored file again. The user's confirmations are never touched."""
    await _own_document(deps, user_id, doc_id)
    try:
        await deps.queue.enqueue(user_id, doc_id, mark_queued=True)
    except JobAlreadyOpen:
        raise DocumentConflictError(JOB_OPEN, code="job_open") from None
    except Exception as exc:
        log.error("document_reprocess_failure type=%s doc=%s", type(exc).__name__, doc_id)
        raise DocumentServiceUnavailableError(UNAVAILABLE) from None
    log.info("document_reprocess_queued doc=%s", doc_id)
    return DocumentCreated(id=doc_id, status=str(DocStatus.QUEUED))


# -- page text (Slice 8, R2) ------------------------------------------------------------------


@router.get(
    "/v1/documents/{doc_id}/pages/{page}",
    response_model=PageTextOut,
    responses=_conflict_responses(document_not_ready=NOT_READY),
)
async def get_page_text(
    doc_id: str,
    page: Annotated[int, PathParam(ge=1, le=MAX_PAGE_NUMBER)],
    response: Response,
    user_id: UserId,
    deps: Deps,
) -> PageTextOut:
    """The text of one page of the caller's own ready document, for showing a cited quote in place.

    Not stored anywhere by the page; never logged. Foreign, missing and unknown ids are one 404.
    """
    response.headers["Cache-Control"] = "no-store"
    row = await _own_document(deps, user_id, doc_id)
    if row["status"] != DocStatus.READY:
        raise DocumentConflictError("The document is not ready yet.", code="document_not_ready")
    reader = getattr(deps.store, "page_text", None)
    if reader is None:  # libs/db has no read method yet: fail closed, fixed text
        log.error("page_text_not_wired doc=%s", doc_id)
        raise DocumentServiceUnavailableError(UNAVAILABLE)
    meta = next((p for p in await deps.store.get_pages(user_id, doc_id) if p["page"] == page), None)
    text: str | None = await reader(user_id, doc_id, page) if meta is not None else None
    if meta is None or text is None:
        raise _not_found()
    truncated = len(text) > MAX_PAGE_TEXT_CHARS
    log.info("document_page_read doc=%s page=%d chars=%d", doc_id, page, len(text))
    return PageTextOut(
        page=page,
        text=text[:MAX_PAGE_TEXT_CHARS],
        text_source=meta["text_source"],
        quality=meta["quality"],
        truncated=truncated,
    )
