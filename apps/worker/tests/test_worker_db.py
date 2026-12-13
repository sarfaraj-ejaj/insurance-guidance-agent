import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from guidance_core.settings import get_settings
from guidance_db import (
    PgDocumentStore,
    PgJobQueue,
    PgPrivatePassageStore,
    make_engine,
    session_scope,
)
from guidance_db.migrate import run_migrations
from guidance_db.urls import derive_app_url, derive_worker_url
from guidance_documents import LocalBlobStore
from guidance_ingestion.testing import fake_policy_pdf
from guidance_llm import FakeGateway
from guidance_worker import Deps, run_once
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

pytestmark = pytest.mark.db


class Wide1024Gateway(FakeGateway):
    """FakeGateway vectors are at most 32 floats (sha256 digest); pad to the table's 1024."""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [(v * 32)[:1024] for v in await super().embed(texts)]


@pytest.fixture
def owner_url() -> Iterator[str]:
    base = make_url(os.environ.get("GUIDANCE_DATABASE_URL") or get_settings().database_url)
    name = f"guidance_test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    url = base.set(database=name).render_as_string(hide_password=False)
    try:
        run_migrations(url, "upgrade", "head")
        yield url
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


async def test_worker_end_to_end_with_isolation(owner_url: str, tmp_path: Path) -> None:
    app_engine = make_engine(derive_app_url(owner_url))
    worker_engine = make_engine(derive_worker_url(owner_url))
    docs = PgDocumentStore(app_engine)
    queue = PgJobQueue(app_engine)
    blobs = LocalBlobStore(tmp_path / "blobs")
    user_a, user_b = "user-a", "user-b"

    pdf = fake_policy_pdf(1)
    doc = await docs.create(
        user_a,
        {
            "kind": "policy",
            "content_type": "application/pdf",
            "size_bytes": len(pdf),
            "sha256": "0" * 64,
            "blob_key": blobs.put(pdf),
        },
    )
    await queue.enqueue(user_a, doc["id"])

    deps = Deps(
        queue=PgJobQueue(worker_engine),
        documents=PgDocumentStore(worker_engine),
        passages=PgPrivatePassageStore(worker_engine),
        blobs=blobs,
        gateway=Wide1024Gateway([{}], dim=32),
    )
    assert await run_once(deps) is True
    assert await run_once(deps) is False

    got = await docs.get(user_a, doc["id"])
    assert got is not None
    assert (got["status"], got["error_code"]) == ("ready", None)
    assert len(await docs.get_fields(user_a, doc["id"])) == 6

    passages = PgPrivatePassageStore(app_engine)
    assert await passages.fulltext(user_a, "policy", 10)
    assert await passages.fulltext(user_b, "policy", 10) == []
    assert await passages.vector(user_b, [0.1] * 1024, 10) == []
    assert await docs.get(user_b, doc["id"]) is None

    # the worker role sees nothing private without a user context
    with session_scope(None, engine=worker_engine) as s:
        assert s.execute(text("SELECT count(*) FROM document")).scalar_one() == 0
        assert s.execute(text("SELECT count(*) FROM private_passage")).scalar_one() == 0
    app_engine.dispose()
    worker_engine.dispose()
