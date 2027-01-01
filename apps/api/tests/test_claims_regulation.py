"""Claim responses that cite the regulatory library. Fictional regulator only."""

from collections.abc import Sequence
from datetime import date
from typing import Any

from guidance_domain import Passage, SourceType
from guidance_orchestration.claim_adapters import build_regulation_retriever
from guidance_orchestration.claims import ClaimPlanResult
from guidance_reasoning import NEED_EVENT_DATE, SOURCE_WITHDRAWN
from test_claims_routes import H_A, Rig

QUOTE = "An insurer is to acknowledge a grievance."
PASSAGE = Passage(
    id="d1.v1.1.0",
    source_id="d1",
    title="Invented Circular",
    text=QUOTE,
    version="v1",
    source_type=SourceType.regulation,
    page=3,
    publisher="Fictional Insurance Authority",
    reference_no="FIA/1",
    issued_on=date(2020, 1, 1),
    effective_from=date(2020, 2, 1),
    effective_to=date(2021, 1, 1),
    clause_ref="1.",
    source_url="https://example.invalid/c1",
)


class Reader:
    def __init__(self) -> None:
        self.withdrawn: set[str] = set()

    async def get(self, passage_id: str, version_id: str) -> Passage | None:
        if version_id in self.withdrawn:
            return None
        return PASSAGE if (passage_id, version_id) == (PASSAGE.id, "v1") else None

    async def withdrawn_versions(self, version_ids: Sequence[str]) -> set[str]:
        return self.withdrawn & set(version_ids)


def row() -> dict[str, Any]:
    return {
        "id": "itm_reg", "item_code": "regulation_grievance_insurer", "category": "escalation",
        "found": True, "label_code": "escalate_insurer", "basis": "regulation_says",
        "quote": QUOTE, "knowledge_passage_id": PASSAGE.id, "regulation_version_id": "v1",
        "document_id": None, "page": None, "state": "todo", "rule": None, "due_date": None,
    }  # fmt: skip


async def seeded(rig: Rig, reader: Reader, event_date: date | None = date(2020, 6, 1)) -> str:
    rig.rt.regulation = reader
    case = {
        "claim_type": "cashless", "policy_document_id": "pol-a", "admission_date": None,
        "discharge_date": None, "event_date": event_date, "generator_version": "g",
        "catalogue_version": "c",
    }  # fmt: skip
    return (await rig.store.create_case("user-a", case, [row()]))["id"]


async def test_stored_regulation_item_has_citation_fields_and_version_note() -> None:
    rig = Rig()
    case_id = await seeded(rig, Reader())
    async with rig.client() as c:
        r = await c.get(f"/v1/private/claims/{case_id}", headers=H_A)
    assert r.status_code == 200, r.text
    item = r.json()["items"][0]
    assert "has changed since" in item["version_note"]
    assert item["citation"] == {
        "source": "regulation", "document_id": None, "page": 3, "quote": QUOTE,
        "passage_id": PASSAGE.id, "version": "v1", "read_by": "text_layer",
        "publisher": "Fictional Insurance Authority", "reference_no": "FIA/1",
        "issued_on": "2020-01-01", "effective_from": "2020-02-01",
        "effective_to": "2021-01-01", "clause_ref": "1.",
        "source_url": "https://example.invalid/c1",
    }  # fmt: skip


async def test_withdrawn_version_is_labelled_on_read_and_on_tick() -> None:
    rig, reader = Rig(), Reader()
    case_id = await seeded(rig, reader)
    reader.withdrawn = {"v1"}
    async with rig.client() as c:
        item = (await c.get(f"/v1/private/claims/{case_id}", headers=H_A)).json()["items"][0]
        assert item["version_note"] == SOURCE_WITHDRAWN
        assert item["citation"]["publisher"] is None
        r = await c.patch(
            f"/v1/private/claims/{case_id}/items/{item['id']}",
            json={"state": "done"},
            headers=H_A,
        )
    assert r.status_code == 200 and r.json()["version_note"] == SOURCE_WITHDRAWN


async def test_library_notices_of_a_new_checklist_are_shown() -> None:
    rig = Rig()
    plain = rig.generate

    async def generate(*args: Any, **kw: Any) -> ClaimPlanResult:
        result = await plain(*args, **kw)
        result.notices.append(NEED_EVENT_DATE)
        return result

    rig.rt.generate = generate
    async with rig.client() as c:
        r = await c.post("/v1/private/claims", json={"claim_type": "cashless"}, headers=H_A)
        case_id = r.json()["case_id"]
        await rig.settle()
        url = f"/v1/private/claims/{case_id}"
        assert NEED_EVENT_DATE in (await c.get(url, headers=H_A)).json()["notices"]
        r = await c.post(f"{url}/refresh", headers=H_A)
        assert r.json()["notices"].count(NEED_EVENT_DATE) == 1
        r = await c.patch(url, json={"event_date": "2026-12-01"}, headers=H_A)
        assert NEED_EVENT_DATE not in r.json()["notices"]  # said before the date was known


def test_real_wiring_cites_the_library() -> None:
    import inspect

    from guidance_api import claim_wiring

    source = inspect.getsource(claim_wiring)
    assert "library = build_regulation_retriever()" in source
    assert "regulation=library," in source and "library=library," in source
    assert callable(build_regulation_retriever)


async def test_new_dates_never_keep_a_version_that_does_not_cover_them() -> None:
    rig = Rig()
    case_id = await seeded(rig, Reader())  # cites a version in force in 2020 only
    rig.rt.library = None
    url = f"/v1/private/claims/{case_id}"
    async with rig.client() as c:
        r = await c.patch(url, json={"event_date": "2026-12-01"}, headers=H_A)
        assert r.status_code == 200, r.text
        assert r.json()["items"] == [] and r.json()["event_date"] == "2026-12-01"
        assert (await c.get(url, headers=H_A)).json()["items"] == []
