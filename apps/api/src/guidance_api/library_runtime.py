"""What the library app is built from (Slice 9). Everything is created on first use, so importing
the app needs no database, disk or model; tests inject their own parts.

One ``LibraryRuntime`` per app holds the single ``StaffAuth`` of the process (address counters and
password-check workers).
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any

from guidance_core import Settings, SettingsError
from guidance_documents import BlobStore, LocalBlobStore
from guidance_llm import ModelGateway, create_gateway
from guidance_orchestration.staff_flow import StaffAuth, StaffStore

STAFF_COOKIE = "__Host-guidance_staff"  # noqa: S105 (a cookie name, not a secret)


def checked_blob_dir(raw: str) -> Path:
    """The blob folder, refused when it is inside a source checkout: library files are real
    published documents and must never be able to reach git (AGENTS.md rule 5)."""
    path = Path(raw).resolve()
    if any((parent / ".git").exists() for parent in (path, *path.parents)):
        raise SettingsError("GUIDANCE_BLOB_DIR must be outside the repository for the library app")
    return path


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class LibraryRuntime:
    settings: Settings
    allowed_origins: tuple[str, ...]
    clock: Callable[[], datetime] = _utc_now
    injected_store: Any = None  # PgLibraryStore
    injected_staff_store: StaffStore | None = None
    injected_blobs: BlobStore | None = None
    injected_gateway: ModelGateway | None = None
    # One upload at a time: a file is held in memory while it is stored.
    upload_slot: asyncio.Lock = field(default_factory=asyncio.Lock)

    @cached_property
    def _engine(self) -> Any:
        from guidance_db.library_store import library_engine

        return library_engine()  # the guidance_library role, never the owner

    @cached_property
    def store(self) -> Any:
        if self.injected_store is not None:
            return self.injected_store
        from guidance_db.library_store import PgLibraryStore

        return PgLibraryStore(self._engine)

    @cached_property
    def staff_auth(self) -> StaffAuth:
        store = self.injected_staff_store
        if store is None:
            from guidance_db.library_store import PgStaffStore

            store = PgStaffStore(self._engine)
        return StaffAuth(store, clock=self.clock)

    @cached_property
    def blobs(self) -> BlobStore:
        if self.injected_blobs is not None:
            return self.injected_blobs
        return LocalBlobStore(checked_blob_dir(self.settings.blob_dir))

    @cached_property
    def gateway(self) -> ModelGateway:
        return self.injected_gateway or create_gateway()
