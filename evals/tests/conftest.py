from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from authsupport import AuthRig
from dbsupport import Stack, build_stack, throwaway_database
from guidance_db import PgAuthStore
from sqlalchemy import Engine


@pytest.fixture
def owner_url() -> Iterator[str]:
    yield from throwaway_database()


@pytest.fixture
def stack(owner_url: str, tmp_path: Path) -> Iterator[Stack]:
    s = build_stack(owner_url, tmp_path / "blobs")
    try:
        yield s
    finally:
        s.dispose()


@pytest.fixture
def make_rig(stack: Stack, owner_url: str) -> Iterator[Callable[..., AuthRig]]:
    """Factory for private apps on real stores with real sessions; disposed afterwards."""
    rigs: list[AuthRig] = []

    def make(
        *, store_factory: Callable[[Engine], PgAuthStore] = PgAuthStore, **overrides: Any
    ) -> AuthRig:
        rig = AuthRig(stack, owner_url, store_factory=store_factory, overrides=overrides)
        rigs.append(rig)
        return rig

    try:
        yield make
    finally:
        for r in rigs:
            r.dispose()
