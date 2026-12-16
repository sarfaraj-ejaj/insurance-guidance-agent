"""Private claim checklist routes (Slice 5). Private app only: the public app never imports this.

Thin: validate, call one flow function or one store method, render, return. Identity comes only
from ``UserId``. A case or document that is not the caller's is the same 404 as a missing one.
Wording comes only from ``guidance_reasoning.render`` plus the fixed disclaimer; no response field
or phrase can say a claim is accepted, approved or paid. Logs carry counts and the claim type,
never ids of users or documents, dates or quotes.
"""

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
    ChecklistItem,
    Citation,
    ClaimType,
    ItemCategory,
    ItemState,
    SourceType,
)
from guidance_reasoning import ClaimDates, render
from guidance_reasoning.claim_wording import (
    CATEGORY_HEADINGS,
    CHECKLIST_NOTE,
    DISCLAIMER,
    TICK_NOTE,
)
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from guidance_api.claim_wiring import ClaimRuntime, Row, build_runtime
from guidance_api.deps import UserId, get_runtime

if TYPE_CHECKING:
    from guidance_orchestration.claims import ClaimPlanResult

log = get_logger("guidance_api")

UNAVAILABLE = "Claim checklists are temporarily unavailable. Please try again later."
MAX_OPEN_CASES = 10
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
    source: Literal["your_document", "general_information"]
    document_id: str | None
    page: int | None
    quote: str
    passage_id: str | None
    version: str | None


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


class CaseOut(BaseModel):
    id: str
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
    checklist_note: str
    tick_note: str
    disclaimer: str


class CaseSummary(BaseModel):
    id: str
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


def _row_to_item(row: Row) -> ChecklistItem:
    basis = row.get("basis")
    citation: Citation | None = None
    if basis == Basis.policy_says:
        citation = Citation(
            id=str(row["id"]),
            source_type=SourceType.user_policy,
            document_id=row.get("document_id"),
            page=row.get("page"),
            quote=row.get("quote") or "",
        )
    elif basis == Basis.general_information:
        citation = Citation(
            id=str(row["id"]),
            source_type=SourceType.public_info,
            version=row.get("knowledge_version"),
            passage_id=row.get("knowledge_passage_id"),
            quote=row.get("quote") or "",
        )
    return ChecklistItem(
        item_code=row["item_code"],
        category=ItemCategory(row["category"]),
        found=bool(row["found"]),
        label_code=row["label_code"],
        basis=Basis(basis) if basis else None,
        citation=citation,
        rule=row.get("rule"),
        due_date=row.get("due_date"),
        conflict=bool(row.get("conflict", False)),
        state=ItemState(row.get("state") or "todo"),
    )


def _item_out(row: Row) -> ItemOut:
    item = _row_to_item(row)
    shown = render(item)
    cite = item.citation
    citation = None
    if cite is not None:
        general = item.basis is Basis.general_information
        citation = CitationOut(
            source="general_information" if general else "your_document",
            document_id=cite.document_id,
            page=cite.page,
            quote=cite.quote,
            passage_id=cite.passage_id if general else None,
            version=cite.version if general else None,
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
    )


def _case_out(row: Row, newer: int) -> CaseOut:
    return CaseOut(
        id=str(row["id"]),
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
        items=[_item_out(r) for r in row.get("items", [])],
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


async def _generate(
    rt: ClaimRuntime, user_id: str, claim_type: ClaimType, doc_ids: list[str], dates: ClaimDates
) -> "ClaimPlanResult":
    start = time.perf_counter()
    async with rt.gate:
        try:
            plan = await rt.generate(user_id, claim_type, doc_ids, dates)
        except Exception as exc:  # incl. ClaimUnavailable: say nothing about why
            log.error("claim_generation_failure type=%s", type(exc).__name__)
            raise ClaimUnavailableError(UNAVAILABLE) from None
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
    with _storage():
        newer = await rt.store.newer_documents(user_id, str(row["id"]))
    return _case_out(row, newer)


# ---- routes -------------------------------------------------------------------------------------

router = APIRouter()


@router.post("/v1/private/claims", status_code=201, response_model=CaseOut)
async def create_claim(
    body: CreateClaimRequest, user_id: UserId, rt: Runtime, request: Request
) -> CaseOut:
    dates = ClaimDates(
        admission=body.admission_date, discharge=body.discharge_date, event=body.event_date
    )
    _check_dates(dates, get_runtime(request).clock().date())
    policy, extra = await _usable_documents(
        rt, user_id, body.policy_document_id, body.supporting_document_ids
    )
    with _storage():
        if await rt.store.count_open(user_id) >= MAX_OPEN_CASES:
            raise _limit_error()
    doc_ids = [policy["id"], *(d["id"] for d in extra)]
    plan = await _generate(rt, user_id, body.claim_type, doc_ids, dates)
    case = rt.mappers.case_row(
        claim_type=body.claim_type, policy_document_id=policy["id"], dates=dates, result=plan
    )
    items = _rows(rt, plan, policy["id"], (policy, *extra))
    try:
        with _storage():
            row = await rt.store.create_case(user_id, case, items, max_open=MAX_OPEN_CASES)
    except ClaimLimitExceeded:
        raise _limit_error() from None
    return await _respond(rt, user_id, row)


@router.get("/v1/private/claims", response_model=CaseList)
async def list_claims(user_id: UserId, rt: Runtime) -> CaseList:
    with _storage():
        rows = await rt.store.list_cases(user_id)
    return CaseList(
        cases=[
            CaseSummary(
                id=str(r["id"]),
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
    return _item_out(row)


@router.patch("/v1/private/claims/{case_id}", response_model=CaseOut)
async def update_dates(
    case_id: str, body: DatesRequest, user_id: UserId, rt: Runtime, request: Request
) -> CaseOut:
    """New dates; due dates are recomputed from the stored rules. No model call."""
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
    rules = {
        r["item_code"]: r["rule"]
        for r in row.get("items", [])
        if r.get("rule") is not None and r.get("basis") == Basis.policy_says
    }
    with _storage():
        updated = await rt.store.update_dates(
            user_id, case_id, merged, rt.mappers.recompute(rules, dates)
        )
    if updated is None:
        raise _not_found()
    return await _respond(rt, user_id, updated)


@router.post("/v1/private/claims/{case_id}/refresh", response_model=CaseOut)
async def refresh_claim(case_id: str, user_id: UserId, rt: Runtime) -> CaseOut:
    """Regenerate from the same claim type and dates; ticks are kept by item code. The primary
    policy plus any supporting document the old items cite (and that still exists) are used."""
    row = await _own_case(rt, user_id, case_id)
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
        rt, user_id, claim_type, [policy["id"], *(d["id"] for d in extra)], dates
    )
    items = _rows(rt, plan, policy["id"], (policy, *extra))
    updates = rt.mappers.case_row(
        claim_type=claim_type, policy_document_id=policy["id"], dates=dates, result=plan
    )
    with _storage():
        updated = await rt.store.replace_items(user_id, case_id, items, True, case_updates=updates)
    if updated is None:
        raise _not_found()
    return await _respond(rt, user_id, updated)


@router.delete("/v1/private/claims/{case_id}", status_code=204)
async def delete_claim(case_id: str, user_id: UserId, rt: Runtime) -> Response:
    _check_id(case_id)
    with _storage():
        deleted = await rt.store.delete_case(user_id, case_id)
    if not deleted:
        raise _not_found()
    return Response(status_code=204)
