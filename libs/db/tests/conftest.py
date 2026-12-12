import os
import uuid
from collections.abc import Iterator

import pytest
from guidance_core.settings import get_settings
from guidance_db.migrate import run_migrations
from guidance_db.urls import derive_app_url
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


def _owner_url() -> str:
    return os.environ.get("GUIDANCE_DATABASE_URL") or get_settings().database_url


def _fresh_database() -> Iterator[tuple[str, str]]:
    """Create a throwaway database; yield (owner_url, app_url); drop it afterwards."""
    base = make_url(_owner_url())
    name = f"guidance_test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    owner = base.set(database=name).render_as_string(hide_password=False)
    try:
        yield owner, derive_app_url(owner)
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def fresh_db() -> Iterator[tuple[str, str]]:
    yield from _fresh_database()


@pytest.fixture(scope="module")
def migrated_db() -> Iterator[tuple[str, str]]:
    for owner, app in _fresh_database():
        run_migrations(owner, "upgrade", "head")
        yield owner, app
