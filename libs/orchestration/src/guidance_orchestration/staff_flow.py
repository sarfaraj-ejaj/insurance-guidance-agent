"""Library staff: login, sessions, submit and approve (Slice 9, D6/D7). Library app only.

The database enforces who may do what; these flows add the login rules and the content hash.
Errors: ``StaffLoginError`` for login, ``guidance_db.library_store.LibraryError`` for review.
Calls with no logic of their own (mark_checked, return_version, withdraw, restore, the reads) go to
``PgLibraryStore`` directly.

Never log usernames, passwords, codes, tokens or document text.
"""

import asyncio
import hashlib
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from guidance_auth import (
    Decision,
    StaffLimits,
    StaffLoginCounts,
    decide_staff_login,
    hash_token,
    is_staff_token,
    mint_staff_token,
    staff_session_times,
    totp_secret_from_base32,
    verify_staff_credentials,
)
from guidance_auth.staff import STAFF_IDLE_MINUTES
from guidance_core import GuidanceError, get_logger
from guidance_db.library_store import LibraryError
from guidance_ingestion import LIBRARY_LIMITS, mostly_devanagari
from guidance_knowledge import content_hash_version
from guidance_llm import GatewayError, ModelGateway

log = get_logger("guidance_orchestration")

MAX_USERNAME = 100
MAX_PASSWORD = 1024
MAX_CODE = 10
MAX_TRACKED_ADDRESSES = 1000
MAX_WAITING = 20  # logins waiting for a password check before new ones are turned away


class StaffLoginError(GuidanceError):
    """One answer for unknown account, disabled, wrong password, wrong code and locked."""

    code = "login_failed"
    status = 401

    def __init__(self, code: str = "login_failed", status: int = 401) -> None:
        super().__init__("Sign-in failed.", code=code)
        self.status = status


@dataclass(frozen=True)
class StaffSession:
    session_id: str
    staff_id: str
    role: str
    display_name: str


@dataclass(frozen=True)
class StaffLogin:
    token: str  # set as the cookie; only its hash is stored
    staff_id: str
    role: str
    display_name: str
    idle_expires_at: datetime
    absolute_expires_at: datetime


class StaffStore(Protocol):
    """``guidance_db.library_store.PgStaffStore``."""

    async def get_by_username(self, username: str) -> dict[str, Any] | None: ...

    async def record_failure(
        self, staff_id: str, *, lock_after: int, lock_until: datetime
    ) -> datetime | None: ...

    async def record_success(self, staff_id: str) -> None: ...

    async def accept_totp_step(self, staff_id: str, step: int) -> bool: ...

    async def record_login(self, staff_id: str | None, outcome: str) -> None: ...

    async def create_session(
        self,
        staff_id: str,
        token_hash: str,
        *,
        idle_expires_at: datetime,
        absolute_expires_at: datetime,
    ) -> str: ...

    async def resolve_session(self, token_hash: str, now: datetime) -> dict[str, Any] | None: ...

    async def touch_session(
        self, session_id: str, now: datetime, idle_expires_at: datetime
    ) -> None: ...

    async def revoke_session(self, session_id: str, now: datetime) -> None: ...


Verify = Callable[[str, str | None, str, bytes | None, datetime, int | None], Awaitable[int | None]]


class StaffAuth:
    """One per process: it holds the address counters and the password-check workers."""

    def __init__(
        self,
        store: StaffStore,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        limits: StaffLimits | None = None,
        max_verifying: int = 2,
        verify: Verify | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._limits = limits or StaffLimits()
        self._addresses: OrderedDict[str, deque[datetime]] = OrderedDict()
        self._counting = asyncio.Lock()
        self._slots = asyncio.Semaphore(max_verifying)
        # scrypt is slow and memory hungry: its own small pool, which also holds the bound when a
        # request is cancelled.
        self._pool = ThreadPoolExecutor(max_workers=max_verifying, thread_name_prefix="scrypt")
        self._waiting = 0
        self._verify: Verify = verify or self._verify_in_pool

    async def _verify_in_pool(
        self,
        password: str,
        stored_hash: str | None,
        code: str,
        secret: bytes | None,
        now: datetime,
        last_step: int | None,
    ) -> int | None:
        return await asyncio.get_running_loop().run_in_executor(
            self._pool,
            verify_staff_credentials,
            password,
            stored_hash,
            code,
            secret,
            now,
            last_step,
        )

    def _address_allowed(self, ip: str, now: datetime) -> bool:
        seen = self._addresses.setdefault(ip, deque())
        self._addresses.move_to_end(ip)
        while len(self._addresses) > MAX_TRACKED_ADDRESSES:
            self._addresses.popitem(last=False)
        oldest = now - timedelta(seconds=self._limits.ip_window_seconds)
        while seen and seen[0] <= oldest:
            seen.popleft()
        decision = decide_staff_login(StaffLoginCounts(0, None, len(seen)), now, self._limits)
        if decision is not Decision.ALLOW:
            return False
        seen.append(now)
        return True

    async def _count_attempt(self, username: str, now: datetime) -> tuple[Any, bool]:
        """(account or None, may it be checked). The attempt is counted before the check.

        ``record_failure`` is the count; a success resets it. It locks on the attempt *after* the
        last allowed one, so the returned lock time says whether this attempt is one too many.
        """
        async with self._counting:
            account = await self._store.get_by_username(username)
            if account is None:
                return None, True
            locked = account["locked_until"]
            if locked is not None:
                if now < locked:
                    return account, False
                await self._store.record_success(account["id"])  # the lock has run out
            locked = await self._store.record_failure(
                account["id"],
                lock_after=self._limits.max_account_failures + 1,
                lock_until=now + timedelta(seconds=self._limits.lock_seconds),
            )
            return account, locked is None or locked <= now

    async def login(self, *, username: str, password: str, code: str, ip: str) -> StaffLogin:
        now = self._clock()
        if not self._address_allowed(ip, now):
            raise StaffLoginError("rate_limited", 429)
        if (
            len(username) > MAX_USERNAME
            or len(password) > MAX_PASSWORD
            or len(code) > MAX_CODE
            or self._waiting >= MAX_WAITING
        ):
            raise StaffLoginError()
        self._waiting += 1
        try:
            account, allowed = await self._count_attempt(username, now)
            if not allowed:
                # Same cost as a real check, so a lock does not show that the account exists.
                async with self._slots:
                    await self._verify(password, None, code, None, now, None)
                await self._store.record_login(account["id"], "login_locked")
                raise StaffLoginError()
            async with self._slots:
                step = await self._verify(
                    password,
                    account["password_hash"] if account else None,
                    code,
                    totp_secret_from_base32(account["totp_secret"]) if account else None,
                    now,
                    account["totp_last_step"] if account else None,
                )
        finally:
            self._waiting -= 1
        # The compare-and-set makes one code usable once, also by parallel requests.
        if (
            account is None
            or step is None
            or not await self._store.accept_totp_step(account["id"], step)
        ):
            await self._store.record_login(account["id"] if account else None, "login_failed")
            raise StaffLoginError()
        await self._store.record_success(account["id"])
        token, token_hash = mint_staff_token()
        times = staff_session_times(now)
        await self._store.create_session(
            account["id"],
            token_hash,
            idle_expires_at=times.idle_expires_at,
            absolute_expires_at=times.absolute_expires_at,
        )
        await self._store.record_login(account["id"], "login_ok")
        return StaffLogin(
            token,
            account["id"],
            account["role"],
            account["display_name"],
            times.idle_expires_at,
            times.absolute_expires_at,
        )

    async def resolve(self, token: str) -> StaffSession | None:
        """The live session behind a cookie, with its idle time slid forward; else ``None``."""
        if not is_staff_token(token):
            return None
        now = self._clock()
        row = await self._store.resolve_session(hash_token(token), now)
        if row is None:
            return None
        idle = min(now + timedelta(minutes=STAFF_IDLE_MINUTES), row["absolute_expires_at"])
        await self._store.touch_session(row["id"], now, idle)
        return StaffSession(row["id"], row["staff_id"], row["role"], row["display_name"])

    async def logout(self, token: str) -> None:
        session = await self.resolve(token)
        if session is None:
            return
        await self._store.revoke_session(session.session_id, self._clock())
        await self._store.record_login(session.staff_id, "logout")


# ---- review ----------------------------------------------------------------------------------

# What a person approves. Left out: anything publishing, withdrawing or ticking changes.
_DOCUMENT_FIELDS = ("title", "publisher", "kind", "temporal_basis", "line_of_business")
_VERSION_FIELDS = (
    "id",
    "document_id",
    "reference_no",
    "issued_on",
    "effective_from",
    "declared_effective_to",
    "commencement_quote",
    "commencement_page",
    "language",
    "source_url",
    "licence_basis",
    "file_sha256",
    "supersedes_version_id",
)
_PASSAGE_FIELDS = (
    "id",
    "clause_ref",
    "page",
    "heading",
    "text",
    "reading_text",
    "text_source",
    "quality",
    "included",
    "amendment_pending",
    "effective_from",
)


class LibraryStore(Protocol):
    """The part of ``guidance_db.library_store.PgLibraryStore`` these flows use."""

    async def get_version(self, staff_id: str, version_id: str) -> dict[str, Any] | None: ...

    async def list_documents(self, staff_id: str) -> list[dict[str, Any]]: ...

    async def list_passages(self, staff_id: str, version_id: str) -> list[dict[str, Any]]: ...

    async def submit(
        self, staff_id: str, version_id: str, content_hash: str, revision: int
    ) -> None: ...

    async def publish(self, staff_id: str, version_id: str, content_hash: str) -> None: ...

    async def edit_passage(
        self, staff_id: str, version_id: str, passage_id: str, changes: Mapping[str, Any]
    ) -> None: ...

    async def set_file(
        self, staff_id: str, version_id: str, file_sha256: str, blob_key: str
    ) -> str: ...


@dataclass(frozen=True)
class VersionContent:
    version: dict[str, Any]  # its ``content_hash`` is what was submitted, if anything
    document: dict[str, Any]
    passages: list[dict[str, Any]]
    content_hash: str  # of the content as it is now


async def version_content(store: LibraryStore, staff_id: str, version_id: str) -> VersionContent:
    """One version with everything the approver compares, and its hash."""
    version = await store.get_version(staff_id, version_id)  # first: its revision guards the rest
    if version is None:
        raise LibraryError("not_found")
    documents = await store.list_documents(staff_id)
    document = next((d for d in documents if d["id"] == version["document_id"]), None)
    if document is None:
        raise LibraryError("not_found")
    passages = await store.list_passages(staff_id, version_id)
    digest = content_hash_version(
        {k: document.get(k) for k in _DOCUMENT_FIELDS}
        | {k: version.get(k) for k in _VERSION_FIELDS},
        [{k: p.get(k) for k in _PASSAGE_FIELDS} for p in passages],
    )
    return VersionContent(version, document, passages, digest)


def _check_publishable(content: VersionContent) -> None:
    """Refuse what could be published but never served or cited. The preparer fixes or excludes."""
    for p in content.passages:
        if not p["included"] or p["amendment_pending"]:
            continue
        if not p["text"].strip() or mostly_devanagari(p["text"]):
            raise LibraryError("unsupported_script")
        if not (p["clause_ref"] or "").strip() or p["page"] is None:
            raise LibraryError("missing_clause_ref")


async def submit_version(store: LibraryStore, staff_id: str, version_id: str) -> str:
    """Submit for approval; returns the content hash the approver must send back."""
    content = await version_content(store, staff_id, version_id)
    _check_publishable(content)
    await store.submit(staff_id, version_id, content.content_hash, content.version["revision"])
    return content.content_hash


async def approve_version(
    store: LibraryStore, staff_id: str, version_id: str, content_hash: str
) -> None:
    """Publish what the approver saw: ``content_hash`` must match the content as it is now."""
    content = await version_content(store, staff_id, version_id)
    if content.content_hash != content_hash:
        raise LibraryError("stale_content")
    _check_publishable(content)
    await store.publish(staff_id, version_id, content_hash)


async def edit_passage(
    store: LibraryStore,
    gateway: ModelGateway,
    staff_id: str,
    version_id: str,
    passage_id: str,
    changes: Mapping[str, Any],
) -> None:
    """A preparer's change. New text gets a new embedding, else it is not saved."""
    data = dict(changes)
    data.pop("embedding", None)  # never taken from a caller
    text = data.get("text")
    if isinstance(text, str) and text.strip():
        try:
            data["embedding"] = list((await gateway.embed([text]))[0])
        except (GatewayError, IndexError):
            raise LibraryError("embedding_unavailable") from None
    await store.edit_passage(staff_id, version_id, passage_id, data)


async def attach_file(
    store: LibraryStore,
    staff_id: str,
    version_id: str,
    data: bytes,
    *,
    put: Callable[[bytes], str],
) -> str:
    """Store the official PDF and queue its ingestion; returns the job id."""
    limit = LIBRARY_LIMITS.max_bytes
    if not data.startswith(b"%PDF-") or (limit is not None and len(data) > limit):
        raise LibraryError("invalid")
    key = await asyncio.to_thread(put, data)
    return await store.set_file(staff_id, version_id, hashlib.sha256(data).hexdigest(), key)


__all__ = [
    "LibraryStore",
    "StaffAuth",
    "StaffLogin",
    "StaffLoginError",
    "StaffSession",
    "StaffStore",
    "VersionContent",
    "approve_version",
    "attach_file",
    "edit_passage",
    "submit_version",
    "version_content",
]
