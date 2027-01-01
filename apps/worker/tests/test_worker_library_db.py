"""A library job end to end as the worker role: queued file to staged passages."""

import hashlib
from pathlib import Path

import pytest
from guidance_db import make_engine
from guidance_db.library_store import (
    PgLibraryJobQueue,
    PgLibraryStore,
    create_staff_user,
    library_engine,
)
from guidance_db.urls import derive_library_url, derive_worker_url
from guidance_documents import LocalBlobStore
from guidance_worker import run_once
from test_worker_db import Wide1024Gateway, owner_url  # noqa: F401 - fixture
from test_worker_library import invented_pdf
from worker_fakes import Harness

pytestmark = pytest.mark.db


async def test_library_job_end_to_end(owner_url: str, tmp_path: Path) -> None:  # noqa: F811
    staff = create_staff_user(
        make_engine(owner_url),
        username="preparer",
        display_name="Invented Preparer",
        role="preparer",
        password_hash="not-used",
        totp_secret="not-used",
    )
    store = PgLibraryStore(library_engine(derive_library_url(owner_url)))
    document = await store.create_document(
        staff,
        {
            "title": "Invented Circular",
            "publisher": "Invented Authority",
            "kind": "circular",
            "temporal_basis": "event_date",
        },
    )
    version = await store.create_version(staff, document, {})

    h = Harness(tmp_path)
    h.deps.blobs = blobs = LocalBlobStore(tmp_path / "blobs")
    h.deps.library_queue = PgLibraryJobQueue(make_engine(derive_worker_url(owner_url)))
    h.deps.gateway = Wide1024Gateway([{}], dim=32)
    data = invented_pdf(2)
    await store.set_file(staff, version, hashlib.sha256(data).hexdigest(), blobs.put(data))

    assert await run_once(h.deps) is True
    assert await run_once(h.deps) is False
    row = await store.get_version(staff, version)
    assert row is not None and row["state"] == "in_preparation"
    passages = await store.list_passages(staff, version)
    assert {p["page"] for p in passages} == {1, 2}
