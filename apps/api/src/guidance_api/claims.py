"""Private claim checklist routes (Slice 5). Private app only: the public app never imports this.

Thin: validate, call one flow function or one store method, render, return. Identity comes only
from ``UserId``. A case or document that is not the caller's is the same 404 as a missing one.
Wording comes only from ``guidance_reasoning.render`` plus the fixed disclaimer; no response field
or phrase can say a claim is accepted, approved or paid. Logs carry counts and the claim type,
never ids of users or documents, dates or quotes.
"""

import asyncio
import re
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from guidance_core import GuidanceError, NotFoundError, ValidationError, get_logger
from guidance_db import ClaimLimitExceeded
from guidance_domain import (
    Basis,
    ClaimProgress,
    ClaimStatus,
    ClaimType,
    ItemCategory,
    ItemState,
    TextSource,
)
from guidance_reasoning import ClaimDates
from guidance_reasoning.claim_wording import (
    CATEGORY_HEADINGS,
    CHECKLIST_NOTE,
    DISCLAIMER,
    TICK_NOTE,
)
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from guidance_api.claim_wiring import ClaimRuntime, ProgressFn, Row, build_runtime
from guidance_api.common import model_error
from guidance_api.deps import UserId, get_runtime

if TYPE_CHECKING:
    from guidance_orchestration.claim_library import RegulationSources
    from guidance_orchestration.claims import ClaimPlanResult

log = get_logger("guidance_api")

UNAVAILABLE = "Claim checklists are temporarily unavailable. Please try again later."
GENERATING_MESSAGE = "Your checklist is being prepared. Check again in a few seconds."
FAILED_MESSAGE = "The checklist could not be created. Please try again."
CLAIM_BUDGET_S = 120.0  # same as the flow's own budget (guidance_orchestration.budget)
BACKSTOP_S = CLAIM_BUDGET_S + 10.0  # the route's own stop if the flow does not return
PENDING_VERSION = "pending"  # placeholder until the flow has produced the real versions
# Fixed failure codes written to the log (never a message): the only thing recorded about why.
FAILURE_CODES = ("gateway_busy", "request_timeout", "generation_failed", "storage_failed")
MAX_OPEN_CASES = 10
MAX_CASE_NOTICES = 1000  # cases whose library notices are remembered
MAX_SUPPORTING = 3
PAST_DAYS = 3653  # about 10 years
FUTURE_DAYS = 366
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
DocId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class ClaimUnavailableError(GuidanceError):
    code = "service_unavailable"
    status = 503


class ClaimConflictError(GuidanceError):
    status = 409


# ---- requests (no free text: enums, ids and dates only; unknown fields are refused) ------------


class CreateClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_type: ClaimType
    policy_document_id: DocId | None = None
    supporting_document_ids: list[DocId] = Field(default_factory=list, max_length=MAX_SUPPORTING)
    admission_date: date | None = None
    discharge_date: date | None = None
    event_date: date | None = None


class DatesRequest(BaseModel):
    """Only the dates named are changed; an explicit null clears one."""

    model_config = ConfigDict(extra="forbid")

    admission_date: date | None = None
    discharge_date: date | None = None
    event_date: date | None = None


class ItemStateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: ItemState


# ---- responses (no field can express an outcome) ------------------------------------------------


class CitationOut(BaseModel):
    source: Literal["your_document", "general_information", "regulation"]
    document_id: str | None
    page: int | None
    quote: str
    passage_id: str | None
    version: str | None
    read_by: TextSource  # "ocr": the quote is our reading of a scan
    # Regulation citations only; null when not known or when the source was withdrawn.
    publisher: str | None = None
    reference_no: str | None = None
    issued_on: date | None = None
    effective_from: date | None = None
    effective_to: date | None = None  # exclusive
    clause_ref: str | None = None
    source_url: str | None = None


class ItemOut(BaseModel):
    id: str
    item_code: str
    category: ItemCategory
    found: bool
    label: str
    detail: str
    basis: Basis | None
    citation: CitationOut | None
    due_date: date | None
    due_basis: str | None
    conflict: bool
    state: ItemState
    version_note: str | None = None  # about the cited regulation's version; show with the item


class CreateAccepted(BaseModel):
    """202: the checklist is being built; poll ``GET /v1/private/claims/{case_id}``."""

    model_config = ConfigDict(
        json_schema_extra={"examples": [{"case_id": "clm_0123abcd", "status": "generating"}]}
    )

    case_id: str
    status: ClaimStatus


class CaseOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "id": "clm_0123abcd",
                    "status": "generating",
                    "progress": {"done": 2, "total": 5},
                    "message": GENERATING_MESSAGE,
                    "items": [],
                }
            ]
        }
    )

    id: str
    status: ClaimStatus
    progress: ClaimProgress | None
    message: str | None
    claim_type: ClaimType
    policy_document_id: str
    admission_date: date | None
    discharge_date: date | None
    event_date: date | None
    generated_at: datetime
    generator_version: str
    catalogue_version: str
    newer_documents_since: int
    headings: dict[str, str]
    items: list[ItemOut]
    notices: list[str]
    checklist_note: str
    tick_note: str
    disclaimer: str


class CaseSummary(BaseModel):
    id: str
    status: ClaimStatus
    claim_type: ClaimType
    generated_at: datetime
    counts: dict[str, int]
    disclaimer: str


class CaseList(BaseModel):
    cases: list[CaseSummary]
    disclaimer: str


# ---- runtime ------------------------------------------------------------------------------------

_runtime_cache: list[ClaimRuntime] = []


def get_claim_runtime() -> ClaimRuntime:
    """Built on first request, never at import time. Tests override this dependency."""
    if not _runtime_cache:
        try:
            _runtime_cache.append(build_runtime())
        except Exception as exc:
            log.error("claim_wiring_failure type=%s", type(exc).__name__)
            raise ClaimUnavailableError(UNAVAILABLE) from None
    return _runtime_cache[0]


Runtime = Annotated[ClaimRuntime, Depends(get_claim_runtime)]


@contextmanager
def _storage() -> Iterator[None]:
    """Any storage failure becomes a generic 503 (class name logged, never the message)."""
    try:
        yield
    except (GuidanceError, ClaimLimitExceeded):
        raise
    except Exception as exc:
        log.error("claim_store_failure type=%s", type(exc).__name__)
        raise ClaimUnavailableError(UNAVAILABLE) from None


def _not_found() -> NotFoundError:
    return NotFoundError("Claim checklist not found.")


def _doc_not_found() -> NotFoundError:
    return NotFoundError("Document not found.")


def _check_id(value: str) -> None:
    if _ID.fullmatch(value) is None:
        raise _not_found()


# ---- mapping ------------------------------------------------------------------------------------


def _item_out(
    rt: ClaimRuntime, row: Row, case: Row, sources: "RegulationSources | None"
) -> ItemOut:
    item = rt.mappers.item_from_row(row, sources.passages if sources else None)
    shown = rt.mappers.render(
        item,
        event_date=case.get("event_date"),
        admission_date=case.get("admission_date"),
        today=rt.mappers.today(),
        withdrawn_version_ids=sources.withdrawn if sources else (),
    )
    cite = item.citation
    citation = None
    if cite is not None:
        law = item.basis is Basis.regulation_says
        general = item.basis is Basis.general_information
        source: Literal["your_document", "general_information", "regulation"] = "your_document"
        if general:
            source = "general_information"
        elif law:
            source = "regulation"
        citation = CitationOut(
            source=source,
            document_id=cite.document_id,
            page=cite.page,
            quote=cite.quote,
            passage_id=cite.passage_id if general or law else None,
            version=cite.version if general or law else None,
            read_by=cite.read_by,
            publisher=cite.publisher,
            reference_no=cite.reference_no,
            issued_on=cite.issued_on,
            effective_from=cite.effective_from,
            effective_to=cite.effective_to,
            clause_ref=cite.clause_ref,
            source_url=cite.source_url,
        )
    return ItemOut(
        id=str(row["id"]),
        item_code=item.item_code,
        category=item.category,
        found=item.found,
        label=shown.label,
        detail=shown.detail,
        basis=item.basis,
        citation=citation,
        due_date=item.due_date,
        due_basis=shown.due_note,
        conflict=item.conflict,
        state=item.state,
        version_note=shown.version_note,
    )


async def _sources(rt: ClaimRuntime, rows: Sequence[Row]) -> "RegulationSources | None":
    """What stored ``regulation_says`` rows cite; ``None`` when the case cites no regulation."""
    if rt.regulation is None or not any(r.get("basis") == Basis.regulation_says for r in rows):
        return None
    with _storage():
        return await rt.mappers.load_sources(rows, rt.regulation)


def _status_of(row: Row) -> ClaimStatus:
    return ClaimStatus(row.get("status") or ClaimStatus.ready)


def _progress_of(row: Row) -> ClaimProgress | None:
    raw = row.get("progress")
    return None if not raw else ClaimProgress(done=raw["done"], total=raw["total"])


def _case_out(
    rt: ClaimRuntime,
    row: Row,
    newer: int,
    notices: list[str],
    sources: "RegulationSources | None",
) -> CaseOut:
    status = _status_of(row)
    return CaseOut(
        id=str(row["id"]),
        status=status,
        progress=_progress_of(row),
        message={
            ClaimStatus.generating: GENERATING_MESSAGE,
            ClaimStatus.failed: FAILED_MESSAGE,
        }.get(status),
        claim_type=ClaimType(row["claim_type"]),
        policy_document_id=row["policy_document_id"],
        admission_date=row.get("admission_date"),
        discharge_date=row.get("discharge_date"),
        event_date=row.get("event_date"),
        generated_at=row["generated_at"],
        generator_version=row["generator_version"],
        catalogue_version=row["catalogue_version"],
        newer_documents_since=newer,
        headings={c.value: h for c, h in CATEGORY_HEADINGS.items()},
        items=[_item_out(rt, r, row, sources) for r in row.get("items", [])],
        notices=notices,
        checklist_note=CHECKLIST_NOTE,
        tick_note=TICK_NOTE,
        disclaimer=DISCLAIMER,
    )


def _rows(
    rt: ClaimRuntime, result: "ClaimPlanResult", primary: str, docs: Sequence[Row]
) -> list[dict[str, Any]]:
    """Store rows from the flow's own builder (``item_rows`` attributes a cross-document
    conflict to the primary policy)."""
    shas = {d["id"]: d["sha256"] for d in docs if d.get("sha256")}
    return rt.mappers.item_rows(result.items, primary_document_id=primary, document_sha256=shas)


def _dates_of(row: Row) -> ClaimDates:
    return ClaimDates(
        admission=row.get("admission_date"),
        discharge=row.get("discharge_date"),
        event=row.get("event_date"),
    )


def _check_dates(dates: ClaimDates, today: date) -> None:
    low, high = today - timedelta(days=PAST_DAYS), today + timedelta(days=FUTURE_DAYS)
    for value in (dates.admission, dates.discharge, dates.event):
        if value is not None and not (low <= value <= high):
            raise ValidationError("A date is outside the range that can be used.")
    if dates.admission and dates.discharge and dates.discharge < dates.admission:
        raise ValidationError("The discharge date cannot be before the admission date.")


# ---- shared steps -------------------------------------------------------------------------------


async def _usable_documents(
    rt: ClaimRuntime, user_id: str, policy_id: str | None, supporting: Sequence[str]
) -> tuple[Row, list[Row]]:
    """The policy (given, or the caller's newest ready policy) plus supporting documents.
    Missing and foreign are the same 404; wrong kind or not ready are 409."""
    with _storage():
        if policy_id is None:
            ready = [
                d
                for d in await rt.documents.list(user_id)
                if d.get("kind") == "policy" and d.get("status") == "ready"
            ]
            if not ready:
                raise ClaimConflictError(
                    "Upload your policy document first.", code="policy_required"
                )
            policy = max(ready, key=lambda d: d["created_at"])
            policy = await rt.documents.get(user_id, policy["id"]) or policy
        else:
            found = await rt.documents.get(user_id, policy_id)
            if found is None:
                raise _doc_not_found()
            policy = found
        extra: list[Row] = []
        for doc_id in dict.fromkeys(supporting):
            if doc_id == policy["id"]:
                continue
            doc = await rt.documents.get(user_id, doc_id)
            if doc is None:
                raise _doc_not_found()
            extra.append(doc)
    if policy.get("kind") != "policy":
        raise ClaimConflictError("Choose a policy document.", code="policy_required")
    for doc in (policy, *extra):
        if doc.get("status") != "ready":
            raise ClaimConflictError("A chosen document is not ready yet.", code="policy_not_ready")
    return policy, extra


def _failure_error(exc: BaseException) -> GuidanceError:
    """The fixed API error for any generation failure; the message of ``exc`` is never read."""
    return model_error(exc) or ClaimUnavailableError(UNAVAILABLE)


async def _generate(
    rt: ClaimRuntime,
    user_id: str,
    claim_type: ClaimType,
    doc_ids: list[str],
    dates: ClaimDates,
    docs: Sequence[Row] = (),
    on_progress: ProgressFn | None = None,
) -> "ClaimPlanResult":
    start = time.perf_counter()
    hashes = {d["id"]: d["sha256"] for d in docs if d.get("sha256")}
    async with rt.gate:
        try:
            async with asyncio.timeout(BACKSTOP_S):
                plan = await rt.generate(
                    user_id, claim_type, doc_ids, dates,
                    on_progress=on_progress, document_hashes=hashes,
                )  # fmt: skip
        except Exception as exc:  # incl. ClaimUnavailable: say nothing about why
            log.error("claim_generation_failure type=%s", type(exc).__name__)
            raise _failure_error(exc) from None
    log.info(
        "claim_generated type=%s docs=%d items=%d found=%d latency_ms=%d",
        claim_type.value,
        len(doc_ids),
        len(plan.items),
        sum(1 for i in plan.items if i.found),
        int((time.perf_counter() - start) * 1000),
    )
    return plan


def _limit_error() -> ClaimConflictError:
    return ClaimConflictError(
        f"You can keep at most {MAX_OPEN_CASES} checklists. Delete one first.", code="claim_limit"
    )


async def _respond(rt: ClaimRuntime, user_id: str, row: Row) -> CaseOut:
    """Every full checklist, new or read back, carries its scan notices."""
    with _storage():
        newer = await rt.store.newer_documents(user_id, str(row["id"]))
        used = {row["policy_document_id"], *(i.get("document_id") for i in row["items"])}
        pages = [p for d in used if d for p in await rt.documents.get_pages(user_id, d)]
    items = [rt.mappers.item_from_row(i) for i in row["items"]]
    notices = rt.mappers.scan_notices(items, pages)
    notices += [n for n in rt.notices.get(str(row["id"]), []) if n not in notices]
    return _case_out(rt, row, newer, notices, await _sources(rt, row["items"]))


def _keep_notices(rt: ClaimRuntime, case_id: str, notices: Sequence[str]) -> None:
    rt.notices.pop(case_id, None)
    if notices:
        while len(rt.notices) >= MAX_CASE_NOTICES:
            rt.notices.pop(next(iter(rt.notices)))
        rt.notices[case_id] = list(notices)


# ---- routes -------------------------------------------------------------------------------------

router = APIRouter()


class _ProgressWriter:
    """Writes ``set_progress`` for the flow's sync ``on_progress`` hook.

    The hook only gets two counts. Writes run as tasks, one at a time and never backwards, and
    ``drain`` waits for them before the final status is written. A failed write is logged by
    exception class only and never stops the generation.
    """

    def __init__(self, rt: ClaimRuntime, user_id: str, case_id: str) -> None:
        self._rt, self._user, self._case = rt, user_id, case_id
        self._lock = asyncio.Lock()
        self._last = -1
        self._tasks: set[asyncio.Task[None]] = set()

    def __call__(self, done: int, total: int) -> None:
        task = asyncio.get_running_loop().create_task(self._write(done, total))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _write(self, done: int, total: int) -> None:
        async with self._lock:
            if done <= self._last:
                return
            try:
                await self._rt.store.set_progress(self._user, self._case, done, total)
                self._last = done
            except Exception as exc:
                log.warning("claim_progress_failure type=%s", type(exc).__name__)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


async def _mark_failed(rt: ClaimRuntime, user_id: str, case_id: str, code: str) -> None:
    log.error("claim_generation_failed code=%s", code)
    try:
        await rt.store.set_status(user_id, case_id, ClaimStatus.failed.value)
    except Exception as exc:  # the stale rule (15 minutes idle reads as failed) is the backstop
        log.error("claim_status_failure type=%s", type(exc).__name__)


async def _run_generation(
    rt: ClaimRuntime,
    user_id: str,
    case_id: str,
    claim_type: ClaimType,
    policy: Row,
    extra: Sequence[Row],
    dates: ClaimDates,
) -> None:
    """Background: generate, store the items, then (and only then) mark the case ready.

    Ends in ``ready`` or ``failed``. Failure codes are fixed labels, never text. A read that says
    ``failed`` (the case went stale while the model was running) is final: nothing is written.
    """
    progress = _ProgressWriter(rt, user_id, case_id)
    try:
        doc_ids = [policy["id"], *(d["id"] for d in extra)]
        try:
            plan = await _generate(
                rt, user_id, claim_type, doc_ids, dates, (policy, *extra), on_progress=progress
            )
        finally:
            await progress.drain()
        items = _rows(rt, plan, policy["id"], (policy, *extra))
        updates = rt.mappers.case_row(
            claim_type=claim_type, policy_document_id=policy["id"], dates=dates, result=plan
        )
        with _storage():
            current = await rt.store.get_case(user_id, case_id)
            if current is None or _status_of(current) is not ClaimStatus.generating:
                return  # deleted, or already failed: a failed read is final, never write ready
            _keep_notices(rt, case_id, plan.notices)
            await rt.store.replace_items(user_id, case_id, items, False, case_updates=updates)
            await rt.store.set_status(user_id, case_id, ClaimStatus.ready.value)
    except GuidanceError as exc:
        code = exc.code if exc.code in FAILURE_CODES else "generation_failed"
        await _mark_failed(rt, user_id, case_id, code)
    except Exception:
        await _mark_failed(rt, user_id, case_id, "generation_failed")


@router.post(
    "/v1/private/claims",
    status_code=202,
    response_model=CreateAccepted,
    responses={
        202: {
            "description": "Accepted. Poll GET /v1/private/claims/{case_id} until status is "
            "ready or failed.",
            "content": {
                "application/json": {"example": {"case_id": "clm_0123abcd", "status": "generating"}}
            },
        },
        409: {"description": "Policy not ready or open-case limit reached."},
        503: {"description": "Temporarily unavailable. Fixed body."},
    },
)
async def create_claim(
    body: CreateClaimRequest, user_id: UserId, rt: Runtime, request: Request
) -> CreateAccepted:
    dates = ClaimDates(
        admission=body.admission_date, discharge=body.discharge_date, event=body.event_date
    )
    now = get_runtime(request).clock()
    _check_dates(dates, now.date())
    policy, extra = await _usable_documents(
        rt, user_id, body.policy_document_id, body.supporting_document_ids
    )
    with _storage():
        if await rt.store.count_open(user_id) >= MAX_OPEN_CASES:
            raise _limit_error()
    case = {
        "claim_type": body.claim_type.value,
        "policy_document_id": policy["id"],
        "admission_date": dates.admission,
        "discharge_date": dates.discharge,
        "event_date": dates.event,
        "generator_version": PENDING_VERSION,
        "catalogue_version": PENDING_VERSION,
    }
    try:
        with _storage():
            row = await rt.store.create_case(
                user_id, case, [], max_open=MAX_OPEN_CASES, status=ClaimStatus.generating.value
            )
    except ClaimLimitExceeded:
        raise _limit_error() from None
    case_id = str(row["id"])
    task = asyncio.get_running_loop().create_task(
        _run_generation(rt, user_id, case_id, body.claim_type, policy, extra, dates)
    )
    rt.tasks.add(task)
    task.add_done_callback(rt.tasks.discard)
    return CreateAccepted(case_id=case_id, status=ClaimStatus.generating)


@router.get("/v1/private/claims", response_model=CaseList)
async def list_claims(user_id: UserId, rt: Runtime) -> CaseList:
    with _storage():
        rows = await rt.store.list_cases(user_id)
    return CaseList(
        cases=[
            CaseSummary(
                id=str(r["id"]),
                status=_status_of(r),
                claim_type=ClaimType(r["claim_type"]),
                generated_at=r["generated_at"],
                counts=dict(r.get("counts", {})),
                disclaimer=DISCLAIMER,
            )
            for r in rows
        ],
        disclaimer=DISCLAIMER,
    )


async def _own_case(rt: ClaimRuntime, user_id: str, case_id: str) -> Row:
    _check_id(case_id)
    with _storage():
        row = await rt.store.get_case(user_id, case_id)
    if row is None:
        raise _not_found()
    return row


@router.get("/v1/private/claims/{case_id}", response_model=CaseOut)
async def get_claim(case_id: str, user_id: UserId, rt: Runtime) -> CaseOut:
    return await _respond(rt, user_id, await _own_case(rt, user_id, case_id))


@router.patch("/v1/private/claims/{case_id}/items/{item_id}", response_model=ItemOut)
async def set_item_state(
    case_id: str,
    item_id: str,
    body: ItemStateRequest,
    user_id: UserId,
    rt: Runtime,
    request: Request,
) -> ItemOut:
    _check_id(case_id)
    _check_id(item_id)
    now = get_runtime(request).clock()
    with _storage():
        row = await rt.store.set_item_state(user_id, case_id, item_id, body.state.value, now)
    if row is None:
        raise _not_found()
    case = await _own_case(rt, user_id, case_id)  # its dates pick the version label
    return _item_out(rt, row, case, await _sources(rt, [row]))


@router.patch("/v1/private/claims/{case_id}", response_model=CaseOut)
async def update_dates(
    case_id: str, body: DatesRequest, user_id: UserId, rt: Runtime, request: Request
) -> CaseOut:
    """New dates; due dates are recomputed from the stored rules and cited regulation is
    chosen again for them. No model call."""
    row = await _own_case(rt, user_id, case_id)
    merged = {
        "admission_date": row.get("admission_date"),
        "discharge_date": row.get("discharge_date"),
        "event_date": row.get("event_date"),
    }
    for name in body.model_fields_set:
        merged[name] = getattr(body, name)
    dates = ClaimDates(
        admission=merged["admission_date"],
        discharge=merged["discharge_date"],
        event=merged["event_date"],
    )
    _check_dates(dates, get_runtime(request).clock().date())
    rules: dict[str, Any] = {
        r["item_code"]: r["rule"]
        for r in row.get("items", [])
        if r.get("rule") is not None and r.get("basis") == Basis.policy_says
    }
    # Never compute from a scan (D6); None also clears a date that should not be there.
    rules |= {
        r["item_code"]: None for r in row.get("items", []) if r.get("text_source") == TextSource.ocr
    }
    due_dates = rt.mappers.recompute(rules, dates)
    selected = None
    changed = any(merged[name] != row.get(name) for name in merged)
    if changed and _status_of(row) is ClaimStatus.ready:
        selected = await rt.mappers.reselect(
            row.get("items", []),
            claim_type=ClaimType(row["claim_type"]),
            dates=dates,
            regulation=rt.library,
            today=rt.mappers.today(),
        )
    with _storage():
        if selected is None or selected.rows is None:
            updated = await rt.store.update_dates(user_id, case_id, merged, due_dates)
        else:  # one transaction: the dates are never stored beside items for other dates
            items = [
                r | {"due_date": due_dates[r["item_code"]]} if r["item_code"] in due_dates else r
                for r in selected.rows
            ]
            updated = await rt.store.replace_items(
                user_id,
                case_id,
                items,
                True,
                case_updates={**merged, "generated_at": row["generated_at"]},
            )
    if updated is None:
        raise _not_found()
    if changed:
        rt.notices.pop(case_id, None)  # they were about the old dates
        if selected is not None and selected.notices:
            _keep_notices(rt, case_id, selected.notices)
    return await _respond(rt, user_id, updated)


@router.post("/v1/private/claims/{case_id}/refresh", response_model=CaseOut)
async def refresh_claim(case_id: str, user_id: UserId, rt: Runtime) -> CaseOut:
    """Regenerate from the same claim type and dates; ticks are kept by item code. The primary
    policy plus any supporting document the old items cite (and that still exists) are used."""
    row = await _own_case(rt, user_id, case_id)
    was = _status_of(row)
    if was is ClaimStatus.generating:
        raise ClaimConflictError("This checklist is still being prepared.", code="claim_generating")
    cited = [
        r["document_id"]
        for r in row.get("items", [])
        if r.get("document_id") and r["document_id"] != row["policy_document_id"]
    ]
    policy, extra = await _usable_documents(
        rt, user_id, row["policy_document_id"], list(dict.fromkeys(cited))[:MAX_SUPPORTING]
    )
    claim_type, dates = ClaimType(row["claim_type"]), _dates_of(row)
    plan = await _generate(
        rt, user_id, claim_type, [policy["id"], *(d["id"] for d in extra)], dates, (policy, *extra)
    )
    items = _rows(rt, plan, policy["id"], (policy, *extra))
    updates = rt.mappers.case_row(
        claim_type=claim_type, policy_document_id=policy["id"], dates=dates, result=plan
    )
    with _storage():
        updated = await rt.store.replace_items(user_id, case_id, items, True, case_updates=updates)
        if updated is not None and was is ClaimStatus.failed:  # a refresh retries a failed case
            updated = await rt.store.set_status(user_id, case_id, ClaimStatus.ready.value)
    if updated is None:
        raise _not_found()
    _keep_notices(rt, case_id, plan.notices)
    return await _respond(rt, user_id, updated)


@router.delete("/v1/private/claims/{case_id}", status_code=204)
async def delete_claim(case_id: str, user_id: UserId, rt: Runtime) -> Response:
    _check_id(case_id)
    with _storage():
        deleted = await rt.store.delete_case(user_id, case_id)
    if not deleted:
        raise _not_found()
    rt.notices.pop(case_id, None)
    return Response(status_code=204)
