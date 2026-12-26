"""R2: GET /v1/documents/{id}/pages/{n} returns the caller's own page text, never anyone else's."""

import logging
from typing import Any

import httpx
import pytest
from auth_helpers import stub_app
from guidance_api import documents as docs
from guidance_api.documents import DocumentDeps, get_document_deps
from guidance_documents import UploadLimits
from test_documents_routes import FakeBlobs, FakeQueue, FakeStore

H = {"X-Test-User-Id": "user-a"}
H_B = {"X-Test-User-Id": "user-b"}
SECRET = "Hospitalisation is covered up to Rs. 5,00,000 zebra-quokka-secret"


class TextStore(FakeStore):
    """FakeStore plus the read-only ``page_text`` method the route needs from libs/db."""

    def __init__(self) -> None:
        super().__init__()
        self.texts: dict[tuple[str, int], str] = {}

    async def page_text(self, user_id: str, doc_id: str, page: int) -> str | None:
        if await self.get(user_id, doc_id) is None:
            return None
        return self.texts.get((doc_id, page))


def make(status: str = "ready") -> tuple[Any, TextStore, str]:
    store = TextStore()
    app = stub_app()
    deps = DocumentDeps(store, FakeQueue(store), FakeBlobs(), UploadLimits())
    app.dependency_overrides[get_document_deps] = lambda: deps
    store.rows["d1"] = {
        "id": "d1", "owner_user_id": "user-a", "kind": "policy", "status": status,
        "content_type": "application/pdf", "size_bytes": 1, "page_count": 2,
        "error_code": None, "created_at": __import__("datetime").datetime.now(),
    }  # fmt: skip
    store.pages["d1"] = [
        {"page": 1, "text_source": "text_layer", "quality": "good", "reasons": []},
        {"page": 2, "text_source": "ocr", "quality": "poor", "reasons": ["low_confidence"]},
    ]
    store.texts[("d1", 1)] = SECRET
    store.texts[("d1", 2)] = "scanned words"
    return app, store, "d1"


def client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_owner_gets_text_source_and_quality_with_no_store() -> None:
    app, _, d = make()
    async with client(app) as c:
        r = await c.get(f"/v1/documents/{d}/pages/1", headers=H)
        r2 = await c.get(f"/v1/documents/{d}/pages/2", headers=H)
    assert r.status_code == 200
    assert r.json() == {
        "page": 1, "text": SECRET, "text_source": "text_layer", "quality": "good",
        "truncated": False,
    }  # fmt: skip
    assert r.headers["cache-control"] == "no-store"
    assert r2.json()["text_source"] == "ocr" and r2.json()["quality"] == "poor"


async def test_foreign_missing_and_bad_ids_are_the_same_404() -> None:
    app, _, d = make()
    async with client(app) as c:
        foreign = await c.get(f"/v1/documents/{d}/pages/1", headers=H_B)
        missing = await c.get("/v1/documents/nope/pages/1", headers=H)
        no_page = await c.get(f"/v1/documents/{d}/pages/9", headers=H)
        bad = await c.get("/v1/documents/a.b/pages/1", headers=H)
    assert {r.status_code for r in (foreign, missing, no_page, bad)} == {404}
    assert foreign.json()["type"] == missing.json()["type"]
    assert all("zebra" not in r.text for r in (foreign, missing, no_page, bad))


@pytest.mark.parametrize("status", ["queued", "processing", "failed", "needs_review"])
async def test_not_ready_document_is_409(status: str) -> None:
    app, _, d = make(status)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get(f"/v1/documents/{d}/pages/1", headers=H)
    assert r.status_code == 409 and r.json()["type"].endswith("document_not_ready")


@pytest.mark.parametrize("n", ["0", "-1", "abc", "100001"])
async def test_bad_page_number_is_rejected_without_a_lookup(n: str) -> None:
    app, store, d = make()
    async with client(app) as c:
        r = await c.get(f"/v1/documents/{d}/pages/{n}", headers=H)
    assert r.status_code in (404, 422)
    assert "zebra" not in r.text


async def test_text_is_bounded_and_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    app, store, d = make()
    store.texts[(d, 1)] = "x" * (docs.MAX_PAGE_TEXT_CHARS + 500)
    async with client(app) as c:
        r = await c.get(f"/v1/documents/{d}/pages/1", headers=H)
    body = r.json()
    assert len(body["text"]) == docs.MAX_PAGE_TEXT_CHARS and body["truncated"] is True


async def test_requires_a_signed_in_caller() -> None:
    app, _, d = make()
    async with client(app) as c:
        r = await c.get(f"/v1/documents/{d}/pages/1")
    assert r.status_code == 401 and "zebra" not in r.text


async def test_no_page_text_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    app, _, d = make()
    with caplog.at_level(logging.DEBUG):
        async with client(app) as c:
            await c.get(f"/v1/documents/{d}/pages/1", headers=H)
    assert "zebra" not in caplog.text and SECRET not in caplog.text


async def test_store_without_page_text_is_a_fixed_503() -> None:
    """Until libs/db provides ``page_text`` the route fails closed with a fixed body."""
    app, _, d = make()
    plain = FakeStore()
    plain.rows.update(make()[1].rows)
    deps = DocumentDeps(plain, FakeQueue(plain), FakeBlobs(), UploadLimits())
    app.dependency_overrides[get_document_deps] = lambda: deps
    async with client(app) as c:
        r = await c.get(f"/v1/documents/{d}/pages/1", headers=H)
    assert r.status_code == 503 and r.json()["type"].endswith("service_unavailable")
