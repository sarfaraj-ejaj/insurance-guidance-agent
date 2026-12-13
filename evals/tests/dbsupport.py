"""Shared helpers for the db-marked evals: throwaway database, 1024-dim fake gateway, wiring."""

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from guidance_core.settings import get_settings
from guidance_db import (
    PgDocumentStore,
    PgJobQueue,
    PgPrivatePassageStore,
    make_engine,
)
from guidance_db.migrate import run_migrations
from guidance_db.urls import derive_app_url, derive_worker_url
from guidance_documents import LocalBlobStore
from guidance_llm import FakeGateway
from guidance_worker import Deps
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url


class Wide1024Gateway(FakeGateway):
    """FakeGateway vectors are at most 32 floats (sha256 digest); pad to the table's 1024."""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [(v * 32)[:1024] for v in await super().embed(texts)]


def throwaway_database() -> Iterator[str]:
    """Create a migrated, uniquely named database; yield the owner url; drop it afterwards."""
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


@dataclass
class Stack:
    app_engine: Engine
    worker_engine: Engine
    docs: PgDocumentStore
    queue: PgJobQueue
    passages: PgPrivatePassageStore  # app role: what a user-facing path can read
    blobs: LocalBlobStore

    def worker_deps(self, gateway: FakeGateway) -> Deps:
        return Deps(
            queue=PgJobQueue(self.worker_engine),
            documents=PgDocumentStore(self.worker_engine),
            passages=PgPrivatePassageStore(self.worker_engine),
            blobs=self.blobs,
            gateway=gateway,
        )

    def dispose(self) -> None:
        self.app_engine.dispose()
        self.worker_engine.dispose()


def build_stack(owner_url: str, blob_dir: Path) -> Stack:
    app_engine = make_engine(derive_app_url(owner_url))
    return Stack(
        app_engine=app_engine,
        worker_engine=make_engine(derive_worker_url(owner_url)),
        docs=PgDocumentStore(app_engine),
        queue=PgJobQueue(app_engine),
        passages=PgPrivatePassageStore(app_engine),
        blobs=LocalBlobStore(blob_dir),
    )
