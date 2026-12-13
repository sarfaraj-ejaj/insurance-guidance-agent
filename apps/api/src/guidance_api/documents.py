"""Private document routes (upload, status, list, delete). Private app only.

Privacy: file content, field values and quotes appear only in the GET response; logs carry document
ids and sizes, never the user id, filenames or text. Another user's id is always a plain 404.
"""

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Protocol

from fastapi import APIRouter, Depends, Header, Request
from guidance_core import GuidanceError, NotFoundError, get_logger, get_settings
from guidance_db import PgDocumentStore, PgJobQueue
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

log = get_logger("guidance_api")

_USER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_DOC_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_FIELDS_VISIBLE = {DocStatus.READY, DocStatus.NEEDS_REVIEW}
UNAVAILABLE = "The document service is temporarily unavailable. Please try again later."


class UnauthenticatedError(GuidanceError):
    code = "unauthenticated"
    status = 401


class DocumentServiceUnavailableError(GuidanceError):
    code = "service_unavailable"
    status = 503


Rows = list[dict[str, Any]]  # before the class: its `list` method shadows the builtin


class DocumentStoreLike(Protocol):
    async def create(self, user_id: str, doc: dict[str, Any]) -> dict[str, Any]: ...
    async def get(self, user_id: str, doc_id: str) -> dict[str, Any] | None: ...
    async def list(self, user_id: str) -> Rows: ...
    async def delete(self, user_id: str, doc_id: str) -> bool: ...
    async def get_fields(self, user_id: str, doc_id: str) -> Rows: ...


class JobQueueLike(Protocol):
    async def enqueue(self, user_id: str, doc_id: str) -> str: ...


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


def current_user_id(x_test_user_id: Annotated[str | None, Header()] = None) -> str:
    """STUB identity (Slice 4 replaces it). Refused outside local and test environments."""
    if get_settings().env not in ("local", "test"):
        raise UnauthenticatedError("Authentication is required.")
    if x_test_user_id is None or _USER_ID.fullmatch(x_test_user_id) is None:
        raise UnauthenticatedError("Authentication is required.")
    return x_test_user_id


UserId = Annotated[str, Depends(current_user_id)]
Deps = Annotated[DocumentDeps, Depends(get_document_deps)]


class DocumentCreated(BaseModel):
    id: str
    status: str


class FieldOut(BaseModel):
    name: str
    value: str | None
    page: int | None
    quote: str | None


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


class DocumentSummary(BaseModel):
    id: str
    kind: str
    status: str
    created_at: datetime


class DocumentList(BaseModel):
    documents: list[DocumentSummary]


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
    if row["status"] in _FIELDS_VISIBLE:
        fields = [
            FieldOut(name=f["name"], value=f["value"], page=f["page"], quote=f["quote"])
            for f in await deps.store.get_fields(user_id, doc_id)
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
