"""Claim checklist over the fake library: dated items, notices, reading stored rows back."""

from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any

from guidance_domain import Basis, ChecklistItem, ClaimType, TemporalBasis
from guidance_llm import FakeGateway
from guidance_orchestration.claim_library import (
    load_regulation_sources,
    render_claim_item,
)
from guidance_orchestration.claims import (
    ClaimDeps,
    claim_scan_notices,
    generate_claim_plan,
    item_from_row,
    item_rows,
    reselect_regulation,
)
from guidance_reasoning import (
    NEED_EVENT_DATE,
    NO_VERSION_FOR_DATE,
    SOURCE_WITHDRAWN,
    ClaimDates,
)
from guidance_retrieval import InMemoryIndex, Retriever

from .library_support import FakeLibrary, law

NOW = datetime(2044, 6, 1, 6, 0, tzinfo=UTC)
NEW = "A grievance about a claim goes to the grievance officer of the insurer."
OLD = "A grievance about a claim goes to the complaint desk of the insurer."


class NoDocuments:
    async def search(self, *a: Any, **kw: Any) -> list[Any]:
        return []


def library(basis: TemporalBasis = TemporalBasis.event_date) -> FakeLibrary:
    return FakeLibrary(
        [
            law("new", NEW, basis=basis),
            law("old", OLD, version="v1", start=date(2043, 1, 1), end=date(2044, 1, 1)),
        ]
    )


async def plan(event: date | None, lib: FakeLibrary | None):  # noqa: ANN201
    gw = FakeGateway()
    deps = ClaimDeps(
        gateway=gw,
        retriever=NoDocuments(),
        knowledge=NoDocuments(),
        clock=lambda: NOW,
        regulation=None if lib is None else Retriever(InMemoryIndex(), gw, regulation=lib),
    )
    return await generate_claim_plan(
        user_id="u1",
        claim_type=ClaimType.reimbursement,
        document_ids=["d1"],
        dates=ClaimDates(admission=None, discharge=None, event=event),
        deps=deps,
    )


def regulation(items: list[ChecklistItem]) -> list[ChecklistItem]:
    return [i for i in items if i.basis is Basis.regulation_says]


async def test_no_library_changes_nothing() -> None:
    without = await plan(date(2044, 3, 1), None)
    empty = await plan(date(2044, 3, 1), FakeLibrary([]))
    assert without.items == empty.items and without.notices == empty.notices == []


async def test_item_is_the_version_of_the_event_date() -> None:
    result = await plan(date(2043, 3, 3), library())
    [item] = regulation(result.items)
    assert item.citation is not None and item.citation.passage_id == "old"
    assert item.due_date is None and item.rule is None and result.notices == []
    shown = render_claim_item(item, event_date=date(2043, 3, 3), today=date(2044, 6, 1))
    assert "in force on 3 March 2043. It has changed since." in (shown.version_note or "")
    assert claim_scan_notices(result.items) == []


async def test_no_event_date_and_uncovered_date_say_why() -> None:
    unknown = await plan(None, library())
    assert not regulation(unknown.items) and unknown.notices == [NEED_EVENT_DATE]
    early = await plan(date(2041, 1, 1), library())
    assert not regulation(early.items) and early.notices == [NO_VERSION_FOR_DATE]


async def test_current_documents_need_no_event_date() -> None:
    result = await plan(None, library(TemporalBasis.current))
    assert [i.citation.passage_id for i in regulation(result.items) if i.citation] == ["new"]


async def test_scanned_regulation_is_not_the_users_scan() -> None:
    lib = library()
    passage, basis = lib.entries[0]
    lib.entries[0] = (passage.model_copy(update={"text_source": "ocr"}), basis)
    result = await plan(date(2044, 3, 1), lib)
    [item] = regulation(result.items)
    assert result.notices == [] and claim_scan_notices(result.items) == []
    note = render_claim_item(item, event_date=date(2044, 3, 1), today=date(2044, 6, 1))
    assert "scanned page" in (note.version_note or "")


async def test_stored_row_reads_back_and_shows_withdrawal() -> None:
    result = await plan(date(2044, 3, 1), library())
    rows = [r | {"id": "r1"} for r in item_rows(result.items, primary_document_id="d1")]
    [row] = [r for r in rows if r["basis"] == "regulation_says"]
    assert row["regulation_version_id"] == "v2" and row["knowledge_passage_id"] == "new"
    assert row["document_id"] is None and row["knowledge_version"] is None
    assert all(r["regulation_version_id"] is None for r in rows if r is not row)

    class Store:
        withdrawn: set[str] = set()

        async def get(self, passage_id: str, version_id: str):  # noqa: ANN202
            return None if version_id in self.withdrawn else library().entries[0][0]

        async def withdrawn_versions(self, version_ids: Sequence[str]) -> set[str]:
            return self.withdrawn & set(version_ids)

    store = Store()
    sources = await load_regulation_sources(rows, store)
    again = item_from_row(row, sources.passages)
    assert again.citation is not None and again.citation.effective_from == date(2044, 1, 1)
    assert (again.citation.page, again.citation.clause_ref) == (2, "4.1")

    store.withdrawn = {"v2"}
    sources = await load_regulation_sources(rows, store)
    gone = item_from_row(row, sources.passages)
    shown = render_claim_item(
        gone,
        event_date=date(2044, 3, 1),
        today=date(2044, 6, 1),
        withdrawn_version_ids=sources.withdrawn,
    )
    assert SOURCE_WITHDRAWN in (shown.version_note or "")


async def reselect(rows: list[dict[str, Any]], event: date | None):  # noqa: ANN201
    return await reselect_regulation(
        rows,
        claim_type=ClaimType.reimbursement,
        dates=ClaimDates(admission=None, discharge=None, event=event),
        regulation=Retriever(InMemoryIndex(), FakeGateway(), regulation=library()),
        today=date(2044, 6, 1),
    )


async def test_new_dates_reselect_or_drop_the_cited_version() -> None:
    plan_result = await plan(date(2043, 3, 3), library())
    rows = [
        r | {"id": f"r{n}"}
        for n, r in enumerate(item_rows(plan_result.items, primary_document_id="d1"))
    ]
    others = [r for r in rows if r["basis"] != "regulation_says"]

    same = await reselect(rows, date(2043, 4, 4))  # still inside the cited version
    assert same.rows is None and same.notices == []

    later = await reselect(rows, date(2044, 3, 1))
    assert later.rows is not None
    [law_row] = [r for r in later.rows if r["basis"] == "regulation_says"]
    assert law_row["regulation_version_id"] == "v2"
    assert [r for r in later.rows if r["basis"] != "regulation_says"] == others

    for event, notice in ((date(2041, 1, 1), NO_VERSION_FOR_DATE), (None, NEED_EVENT_DATE)):
        gone = await reselect(rows, event)
        assert gone.rows == others and gone.notices == [notice]

    added = await reselect(others, date(2044, 3, 1))  # a date that now allows a citation
    assert added.rows is not None and len(added.rows) == len(others) + 1


async def test_without_a_library_stored_regulation_items_are_dropped() -> None:
    plan_result = await plan(date(2043, 3, 3), library())
    rows = item_rows(plan_result.items, primary_document_id="d1")
    result = await reselect_regulation(
        rows,
        claim_type=ClaimType.reimbursement,
        dates=ClaimDates(admission=None, discharge=None, event=date(2043, 3, 3)),
        regulation=None,
        today=date(2044, 6, 1),
    )
    assert result.rows == [r for r in rows if r["basis"] != "regulation_says"]
