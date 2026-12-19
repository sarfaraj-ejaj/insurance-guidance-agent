"""The one seam between the claim routes and the orchestration flow (Slice 5, A4).

Everything the routes need from outside the API package is described here as small protocols and
built lazily, so importing the app needs neither a database nor a model, and a change of the
flow's names (``guidance_orchestration.claims``) touches this file only.

``build_runtime`` is called on the first claim request and cached by ``claims.get_claim_runtime``;
tests inject their own ``ClaimRuntime`` instead.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Protocol

from guidance_domain import ChecklistItem, ClaimType
from guidance_reasoning import ClaimDates

if TYPE_CHECKING:  # types only: importing the flow at runtime stays inside the builders below
    from guidance_orchestration.claims import ClaimPlanResult

Row = dict[str, Any]
Rows = list[Row]  # DocumentsLike has a `list` method that shadows the builtin


class ClaimStoreLike(Protocol):
    """What the routes use of ``PgClaimStore`` (tests inject an in-memory fake)."""

    async def create_case(
        self,
        user_id: str,
        case: Mapping[str, Any],
        items: Sequence[Mapping[str, Any]],
        *,
        max_open: int | None = None,
    ) -> Row: ...

    async def get_case(self, user_id: str, case_id: str) -> Row | None: ...

    async def list_cases(self, user_id: str) -> list[Row]: ...

    async def set_item_state(
        self, user_id: str, case_id: str, item_id: str, state: str, now: datetime
    ) -> Row | None: ...

    async def update_dates(
        self,
        user_id: str,
        case_id: str,
        dates: Mapping[str, date | None],
        due_dates: Mapping[str, date | None],
    ) -> Row | None: ...

    async def replace_items(
        self,
        user_id: str,
        case_id: str,
        items: Sequence[Mapping[str, Any]],
        keep_state: bool,
        *,
        case_updates: Mapping[str, Any] | None = None,
    ) -> Row | None: ...

    async def delete_case(self, user_id: str, case_id: str) -> bool: ...

    async def count_open(self, user_id: str) -> int: ...

    async def newer_documents(self, user_id: str, case_id: str) -> int: ...


class DocumentsLike(Protocol):
    """The slice of ``PgDocumentStore`` the claim routes read (always as the caller)."""

    async def get(self, user_id: str, doc_id: str) -> Row | None: ...

    async def list(self, user_id: str) -> list[Row]: ...

    async def get_pages(self, user_id: str, doc_id: str) -> Rows: ...


GenerateFn = Callable[[str, ClaimType, list[str], ClaimDates], Awaitable["ClaimPlanResult"]]
ItemRowsFn = Callable[..., list[dict[str, Any]]]
CaseRowFn = Callable[..., dict[str, Any]]
ItemFromRowFn = Callable[[Mapping[str, Any]], ChecklistItem]
ScanNoticesFn = Callable[[Sequence[ChecklistItem], Sequence[Mapping[str, Any]]], list[str]]
RecomputeFn = Callable[
    [Mapping[str, Mapping[str, object] | None], ClaimDates], dict[str, date | None]
]


@dataclass(frozen=True)
class Mappers:
    """The flow's own row mappers and plan-level notices."""

    item_rows: ItemRowsFn
    case_row: CaseRowFn
    recompute: RecomputeFn
    item_from_row: ItemFromRowFn
    scan_notices: ScanNoticesFn


def load_mappers() -> Mappers:
    from guidance_orchestration.claims import (
        case_row,
        claim_scan_notices,
        item_from_row,
        item_rows,
        recompute_due_dates,
    )

    return Mappers(item_rows, case_row, recompute_due_dates, item_from_row, claim_scan_notices)


@dataclass
class ClaimRuntime:
    store: ClaimStoreLike
    documents: DocumentsLike
    generate: GenerateFn
    mappers: Mappers = field(default_factory=load_mappers)
    # One model at a time on this hardware (D4). Created per runtime, so it binds to the loop
    # that first contends for it and tests with their own runtime never share one.
    gate: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))


def build_runtime() -> ClaimRuntime:
    """Real wiring (app role engine, local gateway). Imports the flow only when called."""
    from guidance_db import PgClaimStore, PgDocumentStore, PgPrivatePassageStore
    from guidance_db.session import get_engine
    from guidance_llm import create_gateway
    from guidance_orchestration.claim_adapters import build_knowledge_retriever
    from guidance_orchestration.claims import ClaimDeps, generate_claim_plan
    from guidance_orchestration.private_adapters import PgPrivateRetriever

    engine = get_engine()  # app role, never the owner
    gateway = create_gateway()
    deps = ClaimDeps(
        gateway=gateway,
        retriever=PgPrivateRetriever(PgPrivatePassageStore(engine), gateway),
        knowledge=build_knowledge_retriever(),
        clock=lambda: datetime.now(UTC),
    )

    async def generate(
        user_id: str, claim_type: ClaimType, document_ids: list[str], dates: ClaimDates
    ) -> "ClaimPlanResult":
        return await generate_claim_plan(
            user_id=user_id,
            claim_type=claim_type,
            document_ids=document_ids,
            dates=dates,
            deps=deps,
        )

    return ClaimRuntime(PgClaimStore(engine), PgDocumentStore(engine), generate)
