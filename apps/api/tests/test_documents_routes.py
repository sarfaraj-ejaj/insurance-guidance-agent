import asyncio
import io
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from auth_helpers import FakeAuthStore, make_settings, stub_app
from guidance_api import documents as docs
from guidance_api.documents import DocumentDeps, get_document_deps
from guidance_api.private_app import create_private_app
from guidance_api.public_app import create_public_app
from guidance_db import JobAlreadyOpen, VersionConflict
from guidance_documents import UploadLimits
from pypdf import PdfWriter

H = {"X-Test-User-Id": "user-a"}
H_B = {"X-Test-User-Id": "user-b"}
PDF_HEADERS = {**H, "Content-Type": "application/pdf"}


def tiny_pdf(pages: int = 1) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


Rows = list[dict[str, Any]]


class FakeStore:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.fields: dict[str, list[dict[str, Any]]] = {}
        self.pages: dict[str, list[dict[str, Any]]] = {}
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.conflict_on_write = False
        self.fail_create = False

    async def create(self, user_id: str, doc: dict[str, Any]) -> dict[str, Any]:
        if self.fail_create:
            raise RuntimeError("secret db detail")
        row = {
            **doc,
            "id": uuid.uuid4().hex,
            "owner_user_id": user_id,
            "error_code": None,
            "created_at": datetime.now(UTC),
        }
        self.rows[row["id"]] = row
        return dict(row)

    async def get(self, user_id: str, doc_id: str) -> dict[str, Any] | None:
        row = self.rows.get(doc_id)
        return dict(row) if row and row["owner_user_id"] == user_id else None

    async def list(self, user_id: str) -> Rows:
        return [dict(r) for r in self.rows.values() if r["owner_user_id"] == user_id]

    async def delete(self, user_id: str, doc_id: str) -> bool:
        if await self.get(user_id, doc_id) is None:
            return False
        del self.rows[doc_id]
        return True

    async def set_status(
        self, user_id: str, doc_id: str, status: str, error_code: str | None = None
    ) -> bool:
        if await self.get(user_id, doc_id) is None:
            return False
        self.rows[doc_id].update(status=status, error_code=error_code)
        return True

    async def get_pages(self, user_id: str, doc_id: str) -> Rows:
        return self.pages.get(doc_id, []) if await self.get(user_id, doc_id) else []

    def _state(self, doc_id: str, name: str) -> dict[str, Any] | None:
        f = next((f for f in self.fields.get(doc_id, []) if f["name"] == name), None)
        own = [h for h in self.history.get(doc_id, []) if h["name"] == name]
        if f is None and not own:
            return None
        f, last = f or {}, own[-1] if own else {}
        return {
            "name": name,
            "read_value": f.get("value"),
            "read_by": f.get("text_source", "text_layer"),
            "confidence": f.get("confidence"),
            "page": f.get("page"),
            "quote": f.get("quote"),
            "bbox": f.get("bbox"),
            "action": last.get("action"),
            "user_value": last.get("value"),
            "version": last.get("version", 0),
            "confirmed_read_value": last.get("read_value"),
            "confirmed_at": last.get("created_at"),
        }

    async def get_field_states(self, user_id: str, doc_id: str) -> Rows:
        if await self.get(user_id, doc_id) is None:
            return []
        names = {f["name"] for f in self.fields.get(doc_id, [])}
        names |= {h["name"] for h in self.history.get(doc_id, [])}
        return [s for n in sorted(names) if (s := self._state(doc_id, n))]

    async def add_confirmation(
        self,
        user_id: str,
        doc_id: str,
        name: str,
        action: str,
        value: str | None,
        expected_version: int,
    ) -> dict[str, Any]:
        if await self.get(user_id, doc_id) is None:
            raise LookupError("document not found")
        state = self._state(doc_id, name) or {}
        if self.conflict_on_write or state.get("version", 0) != expected_version:
            raise VersionConflict
        self.history.setdefault(doc_id, []).append(
            {
                "name": name,
                "version": expected_version + 1,
                "action": action,
                "value": value,
                "read_value": state.get("read_value"),
                "created_at": datetime.now(UTC),
            }
        )
        new = self._state(doc_id, name)
        assert new is not None
        return new

    async def get_history(self, user_id: str, doc_id: str, name: str) -> Rows:
        if await self.get(user_id, doc_id) is None:
            return []
        own = [h for h in self.history.get(doc_id, []) if h["name"] == name]
        return [{k: v for k, v in h.items() if k != "name"} for h in reversed(own)]


class FakeQueue:
    def __init__(self, store: "FakeStore | None" = None) -> None:
        self.jobs: list[tuple[str, str]] = []
        self.fail = False
        self.store = store

    async def enqueue(self, user_id: str, doc_id: str, *, mark_queued: bool = False) -> str:
        await asyncio.sleep(0)  # yield, so concurrent requests really interleave
        if self.fail:
            raise RuntimeError("boom")
        if (user_id, doc_id) in self.jobs:
            raise JobAlreadyOpen
        self.jobs.append((user_id, doc_id))
        if mark_queued and self.store is not None:
            await self.store.set_status(user_id, doc_id, "queued", None)
        return "job"


class FakeBlobs:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}

    def put(self, data: bytes) -> str:
        key = uuid.uuid4().hex * 2
        self.data[key] = data
        return key

    def get(self, key: str) -> bytes:
        return self.data[key]

    def delete(self, key: str) -> None:
        self.data.pop(key, None)


@pytest.fixture
def env() -> SimpleNamespace:
    store = FakeStore()
    return SimpleNamespace(store=store, queue=FakeQueue(store), blobs=FakeBlobs())


@pytest.fixture
def app(env: SimpleNamespace):
    a = stub_app()
    deps = DocumentDeps(env.store, env.queue, env.blobs, UploadLimits(max_bytes=5000, max_pages=3))
    a.dependency_overrides[get_document_deps] = lambda: deps
    return a


def client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def upload(c: httpx.AsyncClient, data: bytes, headers=PDF_HEADERS, kind="policy"):
    return await c.post(f"/v1/documents?kind={kind}", content=data, headers=headers)


async def test_upload_happy_path(app, env) -> None:
    pdf = tiny_pdf(2)
    async with client(app) as c:
        r = await upload(c, pdf)
        assert r.status_code == 202
        body = r.json()
        assert set(body) == {"id", "status"} and body["status"] == "queued"
        row = env.store.rows[body["id"]]
        assert row["owner_user_id"] == "user-a"
        assert row["page_count"] == 2 and row["size_bytes"] == len(pdf)
        assert row["content_type"] == "application/pdf" and row["kind"] == "policy"
        assert row["status"] == "queued" and len(row["sha256"]) == 64
        assert env.blobs.data[row["blob_key"]] == pdf
        assert env.queue.jobs == [("user-a", body["id"])]
        assert "filename" not in row


async def test_octet_stream_declared_type_is_ignored(app) -> None:
    async with client(app) as c:
        r = await upload(c, tiny_pdf(), {**H, "Content-Type": "application/octet-stream"})
    assert r.status_code == 202


@pytest.mark.parametrize(
    ("data", "headers", "code"),
    [
        (b"", PDF_HEADERS, "empty"),
        (b"hello world, not a file", {**H, "Content-Type": "text/plain"}, "unsupported_type"),
        (tiny_pdf(), {**H, "Content-Type": "image/png"}, "type_mismatch"),
        (tiny_pdf(5), PDF_HEADERS, "too_many_pages"),
        (b"%PDF-1.4 SECRET-CONTENT garbage", PDF_HEADERS, "malformed"),
    ],
)
async def test_rejections_are_422_without_echo(app, env, data, headers, code) -> None:
    async with client(app) as c:
        r = await upload(c, data, headers)
    assert r.status_code == 422
    assert r.headers["content-type"].startswith("application/problem+json")
    assert r.json()["type"] == f"urn:guidance:error:{code}"
    assert "SECRET-CONTENT" not in r.text and "hello world" not in r.text
    assert not env.store.rows and not env.blobs.data and not env.queue.jobs


async def test_oversize_stream_is_too_large_and_bounded(app, env) -> None:
    seen = 0

    async def gen():
        nonlocal seen
        for _ in range(1000):
            seen += 1
            yield b"%PDF-" + b"x" * 995

    async with client(app) as c:
        r = await c.post("/v1/documents?kind=policy", content=gen(), headers=PDF_HEADERS)
    assert r.status_code == 422
    assert r.json()["type"] == "urn:guidance:error:too_large"
    assert seen < 1000  # stopped reading early
    assert not env.blobs.data


async def test_bad_kind_is_validation_error(app) -> None:
    async with client(app) as c:
        r = await upload(c, tiny_pdf(), kind="selfie")
    assert r.status_code == 422
    assert r.json()["type"] == "urn:guidance:error:validation_error"
    assert "selfie" not in r.text


async def test_rollback_when_enqueue_fails(app, env) -> None:
    env.queue.fail = True
    async with client(app) as c:
        r = await upload(c, tiny_pdf())
    assert r.status_code == 503
    assert "boom" not in r.text
    assert not env.store.rows and not env.blobs.data


async def test_rollback_when_create_fails(app, env) -> None:
    env.store.fail_create = True
    async with client(app) as c:
        r = await upload(c, tiny_pdf())
    assert r.status_code == 503
    assert "secret" not in r.text
    assert not env.store.rows and not env.blobs.data


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Test-User-Id": ""},
        {"X-Test-User-Id": "a b"},
        {"X-Test-User-Id": "x" * 65},
        {"X-Test-User-Id": "a/../b"},
    ],
)
async def test_missing_or_malformed_identity_is_401(app, env, headers) -> None:
    async with client(app) as c:
        r = await c.get("/v1/documents", headers=headers)
        r2 = await c.post("/v1/documents?kind=policy", content=tiny_pdf(), headers=headers)
    assert r.status_code == 401 and r2.status_code == 401
    assert r.headers["content-type"].startswith("application/problem+json")
    assert not env.blobs.data


async def test_stub_identity_ignored_unless_explicitly_enabled(env) -> None:
    a = create_private_app(settings=make_settings(), auth_store=FakeAuthStore())
    deps = DocumentDeps(env.store, env.queue, env.blobs)
    a.dependency_overrides[get_document_deps] = lambda: deps
    async with client(a) as c:
        r = await c.get("/v1/documents", headers=H)
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("application/problem+json")


async def test_get_fields_visible_only_when_ready_or_needs_review(app, env) -> None:
    async with client(app) as c:
        doc_id = (await upload(c, tiny_pdf())).json()["id"]
        env.store.fields[doc_id] = [
            {"name": "policy_number", "value": "FAKE-0001", "page": 1, "quote": "No. FAKE-0001"}
        ]
        for status, visible in [
            ("queued", False),
            ("processing", False),
            ("failed", False),
            ("ready", True),
            ("needs_review", True),
        ]:
            env.store.rows[doc_id]["status"] = status
            r = await c.get(f"/v1/documents/{doc_id}", headers=H)
            assert r.status_code == 200
            body = r.json()
            assert set(body) == {
                "id",
                "kind",
                "status",
                "content_type",
                "size_bytes",
                "page_count",
                "error_code",
                "created_at",
                "fields",
                "pages",
            }
            assert body["status"] == status
            assert bool(body["fields"]) is visible
            if visible:
                [f] = body["fields"]
                got = (f["name"], f["value"], f["page"], f["quote"])
                assert got == ("policy_number", "FAKE-0001", 1, "No. FAKE-0001")
            else:
                assert "FAKE-0001" not in r.text


async def test_list_is_isolated_per_user(app) -> None:
    async with client(app) as c:
        a = (await upload(c, tiny_pdf())).json()["id"]
        b = (await upload(c, tiny_pdf(), {**H_B, "Content-Type": "application/pdf"})).json()["id"]
        la = (await c.get("/v1/documents", headers=H)).json()["documents"]
        lb = (await c.get("/v1/documents", headers=H_B)).json()["documents"]
    assert [d["id"] for d in la] == [a] and [d["id"] for d in lb] == [b]
    assert set(la[0]) == {"id", "kind", "status", "created_at"}


async def test_delete_then_get_404_and_blob_removed(app, env) -> None:
    async with client(app) as c:
        doc_id = (await upload(c, tiny_pdf())).json()["id"]
        assert env.blobs.data
        r = await c.delete(f"/v1/documents/{doc_id}", headers=H)
        assert r.status_code == 204 and r.content == b""
        assert not env.blobs.data and not env.store.rows
        assert (await c.get(f"/v1/documents/{doc_id}", headers=H)).status_code == 404
        assert (await c.delete(f"/v1/documents/{doc_id}", headers=H)).status_code == 404


def _shape(r: httpx.Response) -> dict[str, Any]:
    body = r.json()
    return {k: body[k] for k in ("type", "title", "status", "detail")} | {
        "ct": r.headers["content-type"]
    }


async def test_cross_user_access_is_indistinguishable_from_missing(app, env) -> None:
    async with client(app) as c:
        doc_id = (await upload(c, tiny_pdf())).json()["id"]
        missing = "0" * 32
        g_other = await c.get(f"/v1/documents/{doc_id}", headers=H_B)
        g_missing = await c.get(f"/v1/documents/{missing}", headers=H_B)
        d_other = await c.delete(f"/v1/documents/{doc_id}", headers=H_B)
        d_missing = await c.delete(f"/v1/documents/{missing}", headers=H_B)
        bad = await c.get("/v1/documents/..%2Fx%20y", headers=H_B)
    assert g_other.status_code == d_other.status_code == 404
    assert _shape(g_other) == _shape(g_missing) == _shape(d_other) == _shape(d_missing)
    assert bad.status_code == 404
    assert doc_id in env.store.rows and env.blobs.data  # untouched


async def test_public_app_has_no_document_routes() -> None:
    async with client(create_public_app()) as c:
        r = await c.get("/v1/documents", headers=H)
        r2 = await c.post("/v1/documents?kind=policy", content=tiny_pdf(), headers=PDF_HEADERS)
    assert r.status_code == 404 and r2.status_code == 404


def test_public_app_import_graph_excludes_documents() -> None:
    code = (
        "import sys, guidance_api.public_app; "
        "bad = [m for m in sys.modules if m.split('.')[0] in ('guidance_documents', "
        "'guidance_api') and m in ('guidance_documents', 'guidance_api.documents', "
        "'guidance_api.private_app')]; print(bad); sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stdout + r.stderr


def test_importing_private_app_needs_no_database_or_disk() -> None:
    code = "import guidance_api.private_app, sys; sys.exit(0)"
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stderr


async def test_default_wiring_failure_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> DocumentDeps:
        raise RuntimeError("db password hunter2")

    monkeypatch.setattr(docs, "_build_deps", boom)
    monkeypatch.setattr(docs, "_deps_cache", [])
    async with client(stub_app()) as c:
        r = await c.get("/v1/documents", headers=H)
    assert r.status_code == 503 and "hunter2" not in r.text
