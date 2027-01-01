"""Library (staff) routes: prepare, review and publish regulatory documents (Slice 9).

Thin: validate, call one flow function or one store method, return. Who may do what is decided by
the database functions; the errors it raises become ``problem+json`` in ``library_app``. Logs carry
ids, counts and sizes only, never document text, titles or file contents.
"""

import asyncio
from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Path, Query, Request, Response
from guidance_core import NotFoundError, get_logger
from guidance_db.library_store import LibraryError
from guidance_documents import UploadRejected
from guidance_domain import LineOfBusiness, TemporalBasis, VersionState
from guidance_ingestion import LIBRARY_LIMITS
from guidance_orchestration.staff_flow import (
    approve_version,
    attach_file,
    edit_passage,
    submit_version,
    version_content,
)
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from guidance_api.library_auth import Runtime, Staff
from guidance_api.library_runtime import LibraryRuntime
from guidance_api.upload import read_body

log = get_logger("guidance_api")

UPLOAD_TIMEOUT_S = 600.0
OPEN_STATES = [
    VersionState.draft,
    VersionState.processing,
    VersionState.in_preparation,
    VersionState.submitted,
    VersionState.returned,
]
ID_PATTERN = r"^[A-Za-z0-9._-]{1,200}$"
ItemId = Annotated[str, Path(pattern=ID_PATTERN)]
Id = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Url = Annotated[str, StringConstraints(pattern=r"^https?://\S+$", max_length=2000)]


def max_upload_bytes() -> int:
    assert LIBRARY_LIMITS.max_bytes is not None
    return LIBRARY_LIMITS.max_bytes


# ---- requests ----------------------------------------------------------------------------------


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DocumentCreate(_Body):
    title: Short
    publisher: Short
    kind: Literal["regulations", "rules", "master_circular", "circular"]
    temporal_basis: TemporalBasis
    line_of_business: LineOfBusiness | None = None


class VersionFields(_Body):
    """Only the fields sent are changed."""

    reference_no: Short | None = None
    issued_on: date | None = None
    language: Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}$")] = "en"
    source_url: Url | None = None
    licence_basis: Short | None = None
    supersedes_version_id: Id | None = None


class Dates(_Body):
    """All four together; ``effective_to`` is exclusive."""

    effective_from: date | None
    effective_to: date | None
    commencement_quote: Annotated[str, Field(max_length=2000)] | None
    commencement_page: Annotated[int, Field(ge=1, le=100_000)] | None


class VersionUpdate(VersionFields):
    dates: Dates | None = None


class PassageEdit(_Body):
    """Only the fields sent are changed."""

    clause_ref: Annotated[str, Field(max_length=40)] | None = None
    page: Annotated[int, Field(ge=1, le=100_000)] | None = None
    heading: Annotated[str, Field(max_length=500)] | None = None
    text: Annotated[str, Field(min_length=1, max_length=100_000)] = ""
    included: bool = True
    amendment_pending: bool = False
    effective_from: date | None = None


class Checked(_Body):
    passage_ids: list[Id] = Field(min_length=1, max_length=5000)
    checked: bool = True


class Reason(_Body):
    reason_code: Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,40}$")]


class Approve(_Body):
    content_hash: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


# ---- responses ---------------------------------------------------------------------------------


class Created(BaseModel):
    id: str


class DocumentOut(BaseModel):
    id: str
    title: str
    publisher: str
    kind: str
    temporal_basis: str
    line_of_business: str | None
    created_by: str | None = None
    created_at: datetime | None = None


class DocumentList(BaseModel):
    documents: list[DocumentOut]


class VersionOut(BaseModel):
    id: str
    document_id: str
    reference_no: str | None
    issued_on: date | None
    effective_from: date | None
    declared_effective_to: date | None
    effective_to: date | None
    commencement_quote: str | None
    commencement_page: int | None
    language: str | None
    source_url: str | None
    licence_basis: str | None
    file_sha256: str | None
    state: VersionState
    revision: int
    content_hash: str | None  # what was submitted, if anything
    prepared_by: str | None
    approved_by: str | None
    restore_pending: bool
    created_at: datetime | None
    submitted_at: datetime | None
    approved_at: datetime | None
    withdrawn_at: datetime | None
    review_due: date | None
    supersedes_version_id: str | None


class VersionList(BaseModel):
    versions: list[VersionOut]


class PassageOut(BaseModel):
    id: str
    version_id: str
    position: int
    clause_ref: str | None
    page: int | None
    heading: str | None
    text: str
    reading_text: str | None  # the original reading, when a preparer corrected the text
    text_source: str
    quality: str
    included: bool
    amendment_pending: bool
    effective_from: date | None
    embedding_missing: bool
    edited_by: str | None
    checked_by: str | None


class VersionContentOut(BaseModel):
    version: VersionOut
    document: DocumentOut
    passages: list[PassageOut]
    content_hash: str  # of the content as it is now: send it back to approve


class Submitted(BaseModel):
    content_hash: str


class JobOut(BaseModel):
    job_id: str


class AuditOut(BaseModel):
    id: int
    at: datetime
    staff_id: str | None
    action: str
    document_id: str | None
    version_id: str | None
    content_hash: str | None
    reason_code: str | None


class AuditList(BaseModel):
    events: list[AuditOut]


class HistoryOut(BaseModel):
    versions: list[VersionOut]
    events: list[AuditOut]


class DiffOut(BaseModel):
    """Both passage lists; the screen compares them."""

    previous_version_id: str | None
    previous: list[PassageOut]
    current: list[PassageOut]


def _versions(rows: list[dict[str, Any]]) -> list[VersionOut]:
    return [VersionOut(**r) for r in rows]


async def _version(rt: LibraryRuntime, staff_id: str, version_id: str) -> dict[str, Any]:
    row = await rt.store.get_version(staff_id, version_id)
    if row is None:
        raise NotFoundError("Version not found.")
    return row


async def _passage(
    rt: LibraryRuntime, staff_id: str, version_id: str, passage_id: str
) -> PassageOut:
    row = await rt.store.get_passage(staff_id, version_id, passage_id)
    if row is None:
        raise NotFoundError("Passage not found.")
    return PassageOut(**row)


router = APIRouter(prefix="/library")


# ---- documents and lists ----------------------------------------------------------------------


@router.get("/documents", response_model=DocumentList)
async def list_documents(staff: Staff, rt: Runtime) -> DocumentList:
    rows = await rt.store.list_documents(staff.staff_id)
    return DocumentList(documents=[DocumentOut(**r) for r in rows])


@router.post("/documents", status_code=201, response_model=Created)
async def create_document(body: DocumentCreate, staff: Staff, rt: Runtime) -> Created:
    data = body.model_dump(mode="json", exclude_none=True)
    return Created(id=await rt.store.create_document(staff.staff_id, data))


@router.post("/documents/{document_id}/versions", status_code=201, response_model=Created)
async def create_version(
    document_id: ItemId, body: VersionFields, staff: Staff, rt: Runtime
) -> Created:
    data = body.model_dump(exclude_unset=True)
    return Created(id=await rt.store.create_version(staff.staff_id, document_id, data))


@router.get("/documents/{document_id}/history", response_model=HistoryOut)
async def history(document_id: ItemId, staff: Staff, rt: Runtime) -> HistoryOut:
    found = await rt.store.history(staff.staff_id, document_id)
    return HistoryOut(
        versions=_versions(found["versions"]), events=[AuditOut(**e) for e in found["events"]]
    )


@router.get("/queue", response_model=VersionList)
async def queue(
    staff: Staff, rt: Runtime, state: Annotated[list[VersionState] | None, Query()] = None
) -> VersionList:
    """Versions in the given states (default: all not yet published), oldest first."""
    rows = await rt.store.queue(staff.staff_id, state or OPEN_STATES)
    return VersionList(versions=_versions(rows))


@router.get("/overdue", response_model=VersionList)
async def overdue(staff: Staff, rt: Runtime) -> VersionList:
    """Published versions past their review date (still served)."""
    return VersionList(versions=_versions(await rt.store.overdue_reviews(staff.staff_id)))


@router.get("/audit", response_model=AuditList)
async def audit(
    staff: Staff,
    rt: Runtime,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    before_id: Annotated[int | None, Query(ge=1)] = None,
) -> AuditList:
    rows = await rt.store.audit(staff.staff_id, limit=limit, before_id=before_id)
    return AuditList(events=[AuditOut(**r) for r in rows])


# ---- one version ------------------------------------------------------------------------------


@router.get("/versions/{version_id}", response_model=VersionContentOut)
async def get_version(version_id: ItemId, staff: Staff, rt: Runtime) -> VersionContentOut:
    found = await version_content(rt.store, staff.staff_id, version_id)
    return VersionContentOut(
        version=VersionOut(**found.version),
        document=DocumentOut(**found.document),
        passages=[PassageOut(**p) for p in found.passages],
        content_hash=found.content_hash,
    )


@router.put("/versions/{version_id}", response_model=VersionOut)
async def update_version(
    version_id: ItemId, body: VersionUpdate, staff: Staff, rt: Runtime
) -> VersionOut:
    changes = body.model_dump(exclude_unset=True, exclude={"dates"})
    if changes:
        await rt.store.update_version(staff.staff_id, version_id, changes)
    if body.dates is not None:
        await rt.store.set_dates(staff.staff_id, version_id, **body.dates.model_dump())
    return VersionOut(**await _version(rt, staff.staff_id, version_id))


@router.put(
    "/versions/{version_id}/file",
    status_code=202,
    response_model=JobOut,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def upload_file(version_id: ItemId, request: Request, staff: Staff, rt: Runtime) -> JobOut:
    """The official PDF as the raw body. Queues ingestion; staged passages are replaced."""
    if staff.role != "preparer":  # before reading a large body; the database checks again
        raise LibraryError("not_allowed")
    await _version(rt, staff.staff_id, version_id)
    stored: list[str] = []

    def put(data: bytes) -> str:
        stored.append(rt.blobs.put(data))
        return stored[-1]

    async with rt.upload_slot:
        limit = max_upload_bytes()
        async with asyncio.timeout(UPLOAD_TIMEOUT_S):
            data = await read_body(request, limit)
        if len(data) > limit:
            raise UploadRejected("too_large")
        try:
            job_id = await attach_file(rt.store, staff.staff_id, version_id, data, put=put)
        except Exception:
            for key in stored:  # nothing refers to it
                await asyncio.to_thread(rt.blobs.delete, key)
            raise
    log.info("library_file_stored version=%s size=%d", version_id, len(data))
    return JobOut(job_id=job_id)


@router.get(
    "/versions/{version_id}/file",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}},
)
async def get_file(version_id: ItemId, staff: Staff, rt: Runtime) -> Response:
    """The uploaded file, for comparing page by page in the browser's viewer."""
    key = (await _version(rt, staff.staff_id, version_id))["blob_key"]
    if key is None:
        raise NotFoundError("This version has no file.")
    data = await asyncio.to_thread(rt.blobs.get, key)
    return Response(
        data,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{version_id}.pdf"'},
    )


@router.get("/versions/{version_id}/diff", response_model=DiffOut)
async def diff(version_id: ItemId, staff: Staff, rt: Runtime) -> DiffOut:
    """This version beside the latest published one of the same document."""
    this = await _version(rt, staff.staff_id, version_id)
    published = [
        v
        for v in await rt.store.list_versions(staff.staff_id, this["document_id"])
        if v["id"] != version_id
        and v["state"] in (VersionState.approved, VersionState.superseded)
        and v["effective_from"] is not None
    ]
    previous = max(published, key=lambda v: v["effective_from"], default=None)
    old = await rt.store.list_passages(staff.staff_id, previous["id"]) if previous else []
    new = await rt.store.list_passages(staff.staff_id, version_id)
    return DiffOut(
        previous_version_id=previous["id"] if previous else None,
        previous=[PassageOut(**p) for p in old],
        current=[PassageOut(**p) for p in new],
    )


@router.get("/versions/{version_id}/passages/{passage_id}", response_model=PassageOut)
async def get_passage(
    version_id: ItemId, passage_id: ItemId, staff: Staff, rt: Runtime
) -> PassageOut:
    return await _passage(rt, staff.staff_id, version_id, passage_id)


@router.put("/versions/{version_id}/passages/{passage_id}", response_model=PassageOut)
async def put_passage(
    version_id: ItemId, passage_id: ItemId, body: PassageEdit, staff: Staff, rt: Runtime
) -> PassageOut:
    changes = body.model_dump(exclude_unset=True)
    await edit_passage(rt.store, rt.gateway, staff.staff_id, version_id, passage_id, changes)
    return await _passage(rt, staff.staff_id, version_id, passage_id)


# ---- review -----------------------------------------------------------------------------------


@router.post("/versions/{version_id}/checked", status_code=204)
async def mark_checked(version_id: ItemId, body: Checked, staff: Staff, rt: Runtime) -> None:
    await rt.store.mark_checked(staff.staff_id, version_id, body.passage_ids, body.checked)


@router.post("/versions/{version_id}/submit", response_model=Submitted)
async def submit(version_id: ItemId, staff: Staff, rt: Runtime) -> Submitted:
    return Submitted(content_hash=await submit_version(rt.store, staff.staff_id, version_id))


@router.post("/versions/{version_id}/return", status_code=204)
async def return_version(version_id: ItemId, body: Reason, staff: Staff, rt: Runtime) -> None:
    await rt.store.return_version(staff.staff_id, version_id, body.reason_code)


@router.post("/versions/{version_id}/approve", status_code=204)
async def approve(version_id: ItemId, body: Approve, staff: Staff, rt: Runtime) -> None:
    await approve_version(rt.store, staff.staff_id, version_id, body.content_hash)


@router.post("/versions/{version_id}/withdraw", status_code=204)
async def withdraw(version_id: ItemId, body: Reason, staff: Staff, rt: Runtime) -> None:
    await rt.store.withdraw(staff.staff_id, version_id, body.reason_code)


@router.post("/versions/{version_id}/restore", status_code=204)
async def restore(version_id: ItemId, staff: Staff, rt: Runtime) -> None:
    await rt.store.restore(staff.staff_id, version_id)
