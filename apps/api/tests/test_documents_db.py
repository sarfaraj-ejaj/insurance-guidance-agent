"""One integration test against a throwaway database (needs the Postgres container)."""

import io
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from auth_helpers import make_settings
from guidance_api.documents import DocumentDeps, get_document_deps
from guidance_api.private_app import create_private_app
from guidance_core.settings import get_settings
from guidance_db import PgDocumentStore, PgJobQueue, make_engine
from guidance_db.migrate import run_migrations
from guidance_db.urls import derive_app_url
from guidance_documents import LocalBlobStore
from pypdf import PdfWriter
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

pytestmark = pytest.mark.db


def tiny_pdf(pages: int = 1) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


@pytest.fixture
def migrated_db() -> Iterator[tuple[str, str]]:
    import os

    base = make_url(os.environ.get("GUIDANCE_DATABASE_URL") or get_settings().database_url)
    name = f"guidance_test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    owner = base.set(database=name).render_as_string(hide_password=False)
    try:
        run_migrations(owner, "upgrade", "head")
        yield owner, derive_app_url(owner)
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


async def test_two_users_are_isolated_end_to_end(
    migrated_db: tuple[str, str], tmp_path: Path
) -> None:
    _, app_url = migrated_db
    engine = make_engine(app_url)
    blobs = LocalBlobStore(tmp_path / "blobs")
    app = create_private_app(settings=make_settings(allow_stub_identity=True))
    deps = DocumentDeps(PgDocumentStore(engine), PgJobQueue(engine), blobs)
    app.dependency_overrides[get_document_deps] = lambda: deps
    a = {"X-Test-User-Id": "user-a", "Content-Type": "application/pdf"}
    b = {"X-Test-User-Id": "user-b", "Content-Type": "application/pdf"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        ra = await c.post("/v1/documents?kind=policy", content=tiny_pdf(), headers=a)
        rb = await c.post("/v1/documents?kind=bill", content=tiny_pdf(2), headers=b)
        assert ra.status_code == rb.status_code == 202
        ida, idb = ra.json()["id"], rb.json()["id"]
        files = [p for p in (tmp_path / "blobs").rglob("*") if p.is_file()]
        assert len(files) == 2

        la = (await c.get("/v1/documents", headers=a)).json()["documents"]
        lb = (await c.get("/v1/documents", headers=b)).json()["documents"]
        assert [d["id"] for d in la] == [ida] and [d["id"] for d in lb] == [idb]
        assert (await c.get(f"/v1/documents/{ida}", headers=a)).json()["page_count"] == 1

        # fields, history and reprocess against the real store
        url = f"/v1/documents/{ida}"
        assert (await c.post(f"{url}/reprocess", headers=a)).status_code == 409  # still queued
        deps_store = PgDocumentStore(engine)
        await deps_store.set_status("user-a", ida, "ready")
        await deps_store.save_fields(
            "user-a",
            ida,
            [{"name": "sum_insured", "value": "500000", "page": 1, "text_source": "ocr"}],
        )
        body = {"action": "confirmed", "value": "500000", "expected_version": 0}
        ja = {"X-Test-User-Id": "user-a"}
        put = await c.put(f"{url}/fields/sum_insured", json=body, headers=ja)
        assert put.status_code == 200 and put.json()["usable_value"] == "500000"
        assert (await c.put(f"{url}/fields/sum_insured", json=body, headers=ja)).status_code == 409
        assert (
            await c.put(
                f"{url}/fields/sum_insured", json=body, headers={"X-Test-User-Id": "user-b"}
            )
        ).status_code == 404
        history = (await c.get(f"{url}/fields/sum_insured/history", headers=a)).json()
        assert [v["version"] for v in history["versions"]] == [1]
        assert (await c.get(url, headers=a)).json()["fields"][0]["needs_confirmation"] is False
        assert (await c.post(f"{url}/reprocess", headers=b)).status_code == 404

        assert (await c.get(f"/v1/documents/{ida}", headers=b)).status_code == 404
        assert (await c.delete(f"/v1/documents/{ida}", headers=b)).status_code == 404
        assert len([p for p in (tmp_path / "blobs").rglob("*") if p.is_file()]) == 2

        assert (await c.delete(f"/v1/documents/{ida}", headers=a)).status_code == 204
        assert len([p for p in (tmp_path / "blobs").rglob("*") if p.is_file()]) == 1
        assert (await c.get(f"/v1/documents/{ida}", headers=a)).status_code == 404
        assert (await c.get(f"/v1/documents/{idb}", headers=b)).status_code == 200
    engine.dispose()
