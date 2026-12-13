from collections.abc import Iterator
from pathlib import Path

import pytest
from dbsupport import Stack, build_stack, throwaway_database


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
