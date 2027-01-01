"""Staff login and review flows with fakes. Invented accounts and text only."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from guidance_auth import hash_password, new_totp_secret, totp_code, totp_secret_base32
from guidance_db.library_store import LibraryError
from guidance_llm import FakeGateway, GatewayError
from guidance_orchestration.staff_flow import (
    StaffAuth,
    StaffLoginError,
    approve_version,
    attach_file,
    edit_passage,
    submit_version,
    version_content,
)

PASSWORD = "correct horse battery staple 42"
SECRET = new_totp_secret()
HASH = hash_password(PASSWORD)
START = datetime(2044, 1, 1, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


class Staff:
    """In-memory ``PgStaffStore``."""

    def __init__(self) -> None:
        self.row: dict[str, Any] = {
            "id": "s1",
            "username": "asha",
            "display_name": "Asha",
            "role": "preparer",
            "password_hash": HASH,
            "totp_secret": totp_secret_base32(SECRET),  # text, as PgStaffStore returns it
            "totp_last_step": None,
            "failed_attempts": 0,
            "locked_until": None,
        }
        self.sessions: dict[str, dict[str, Any]] = {}
        self.events: list[str] = []
        self.cas_wins = True

    async def get_by_username(self, username: str) -> dict[str, Any] | None:
        return dict(self.row) if username == self.row["username"] else None

    async def record_failure(self, staff_id: str, *, lock_after: int, lock_until: datetime) -> Any:
        self.events.append("count")
        self.row["failed_attempts"] += 1
        if self.row["failed_attempts"] >= lock_after:
            self.row["locked_until"] = lock_until
        return self.row["locked_until"]

    async def record_success(self, staff_id: str) -> None:
        self.row.update(failed_attempts=0, locked_until=None)

    async def accept_totp_step(self, staff_id: str, step: int) -> bool:
        last = self.row["totp_last_step"]
        if not self.cas_wins or (last is not None and last >= step):
            return False
        self.row["totp_last_step"] = step
        return True

    async def record_login(self, staff_id: str | None, outcome: str) -> None:
        self.events.append(outcome)

    async def create_session(self, staff_id: str, token_hash: str, **times: Any) -> str:
        self.sessions[token_hash] = {
            "id": "sess1",
            "staff_id": staff_id,
            "role": "preparer",
            "display_name": "Asha",
            **times,
        }
        return "sess1"

    async def resolve_session(self, token_hash: str, now: datetime) -> dict[str, Any] | None:
        s = self.sessions.get(token_hash)
        return s if s and s["idle_expires_at"] > now < s["absolute_expires_at"] else None

    async def touch_session(
        self, session_id: str, now: datetime, idle_expires_at: datetime
    ) -> None:
        for s in self.sessions.values():
            s["idle_expires_at"] = idle_expires_at

    async def revoke_session(self, session_id: str, now: datetime) -> None:
        self.sessions.clear()


def code(clock: Clock) -> str:
    return totp_code(SECRET, clock.now)


async def login(auth: StaffAuth, clock: Clock, password: str = PASSWORD, **kw: Any):  # noqa: ANN201
    args = {"username": "asha", "code": code(clock), "ip": "10.0.0.1"} | kw
    return await auth.login(password=password, **args)


async def test_login_resolve_touch_and_logout() -> None:
    store, clock = Staff(), Clock()
    auth = StaffAuth(store, clock=clock)
    got = await login(auth, clock)
    assert got.token.startswith("gst_") and got.role == "preparer"
    assert store.events == ["count", "login_ok"] and store.row["failed_attempts"] == 0
    clock.now += timedelta(minutes=20)
    assert (await auth.resolve(got.token)) is not None
    clock.now += timedelta(minutes=20)  # alive only because the last use slid it
    assert (await auth.resolve(got.token)) is not None
    await auth.logout(got.token)
    assert await auth.resolve(got.token) is None
    assert await auth.resolve("usr_not_a_staff_token") is None


async def test_every_failure_looks_the_same_and_a_code_works_once() -> None:
    store, clock = Staff(), Clock()
    auth = StaffAuth(store, clock=clock)
    errors = []
    for kw in ({"password": "wrong password here"}, {"username": "nobody"}, {"code": "000000"}):
        with pytest.raises(StaffLoginError) as e:
            await login(auth, clock, **kw)
        errors.append((e.value.code, e.value.message))
    await login(auth, clock)
    with pytest.raises(StaffLoginError) as e:  # same code again
        await login(auth, clock)
    errors.append((e.value.code, e.value.message))
    assert len(set(errors)) == 1
    assert store.sessions and store.events.count("login_ok") == 1


async def test_lost_compare_and_set_rejects() -> None:
    store, clock = Staff(), Clock()
    store.cas_wins = False
    with pytest.raises(StaffLoginError):
        await login(StaffAuth(store, clock=clock), clock)
    assert not store.sessions


async def test_five_failures_lock_and_the_lock_expires() -> None:
    store, clock = Staff(), Clock()
    auth = StaffAuth(store, clock=clock)
    for _ in range(5):
        with pytest.raises(StaffLoginError):
            await login(auth, clock, password="wrong password here")
    with pytest.raises(StaffLoginError):
        await login(auth, clock)  # right password, locked
    assert store.events[-1] == "login_locked" and not store.sessions
    clock.now += timedelta(minutes=31)
    await login(auth, clock)


async def test_parallel_guesses_are_counted_before_verifying() -> None:
    store, clock = Staff(), Clock()
    checked: list[str] = []
    running = peak = 0

    async def verify(password: str, *args: Any) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        if args[0] is not None:  # a real check, not the stand-in for a locked account
            checked.append(password)

    auth = StaffAuth(store, clock=clock, verify=verify, max_verifying=2)
    results = await asyncio.gather(
        *(login(auth, clock, password="guess guess guess") for _ in range(9)),
        return_exceptions=True,
    )
    assert all(isinstance(r, StaffLoginError) for r in results)
    assert len(checked) == 5 and peak <= 2


async def test_too_many_attempts_from_one_address() -> None:
    store, clock = Staff(), Clock()
    auth = StaffAuth(store, clock=clock)
    for _ in range(20):
        with pytest.raises(StaffLoginError):
            await login(auth, clock, username="nobody")
    with pytest.raises(StaffLoginError) as e:
        await login(auth, clock)
    assert e.value.code == "rate_limited"


# ---- review flows ----------------------------------------------------------------------------


def passage(pid: str = "p1", **kw: Any) -> dict[str, Any]:
    return {
        "id": pid,
        "clause_ref": "4.1",
        "page": 1,
        "heading": None,
        "text": "The insurer is to reply within fifteen days.",
        "reading_text": "The insurer is to reply within fifteen days.",
        "text_source": "text_layer",
        "quality": "good",
        "included": True,
        "amendment_pending": False,
        "effective_from": None,
        "checked_by": None,
        "edited_by": None,
    } | kw


class Library:
    def __init__(self, *passages: dict[str, Any]) -> None:
        self.version: dict[str, Any] = {
            "id": "v1",
            "document_id": "d1",
            "state": "in_preparation",
            "revision": 3,
            "content_hash": None,
            "file_sha256": "ab",
            "effective_from": date(2044, 1, 1),
        }
        self.passages = list(passages) or [passage()]
        self.calls: list[tuple[Any, ...]] = []

    async def get_version(self, staff_id: str, version_id: str) -> Any:
        return dict(self.version) if version_id == "v1" else None

    async def list_documents(self, staff_id: str) -> list[dict[str, Any]]:
        return [{"id": "d1", "title": "Claims rules", "temporal_basis": "event_date"}]

    async def list_passages(self, staff_id: str, version_id: str) -> list[dict[str, Any]]:
        return [dict(p) for p in self.passages]

    async def submit(
        self, staff_id: str, version_id: str, content_hash: str, revision: int
    ) -> None:
        self.calls.append(("submit", content_hash, revision))
        self.version.update(content_hash=content_hash, state="submitted")

    async def publish(self, staff_id: str, version_id: str, content_hash: str) -> None:
        self.calls.append(("publish", content_hash))

    async def edit_passage(
        self, staff_id: str, version_id: str, passage_id: str, changes: Any
    ) -> None:
        self.calls.append(("edit", passage_id, dict(changes)))

    async def set_file(
        self, staff_id: str, version_id: str, file_sha256: str, blob_key: str
    ) -> str:
        self.calls.append(("file", file_sha256, blob_key))
        return "job1"


async def test_submit_binds_the_revision_and_content_and_approve_checks_it() -> None:
    lib = Library()
    digest = await submit_version(lib, "s1", "v1")
    assert lib.calls == [("submit", digest, 3)]
    assert (await version_content(lib, "s2", "v1")).content_hash == digest
    lib.passages[0]["checked_by"] = "s2"  # ticking a page does not change the content
    await approve_version(lib, "s2", "v1", digest)
    assert lib.calls[-1] == ("publish", digest)
    lib.passages[0]["text"] += " Changed."
    with pytest.raises(LibraryError) as e:
        await approve_version(lib, "s2", "v1", digest)
    assert e.value.code == "stale_content"


@pytest.mark.parametrize(
    ("bad", "expected"),
    [
        (passage(clause_ref=None), "missing_clause_ref"),
        (passage(page=None), "missing_clause_ref"),
        (passage(text=""), "unsupported_script"),
        (passage(text="बीमा नियम दावा " * 5), "unsupported_script"),
    ],
)
async def test_submit_refuses_passages_that_could_never_be_cited(
    bad: dict[str, Any], expected: str
) -> None:
    lib = Library(bad)
    with pytest.raises(LibraryError) as e:
        await submit_version(lib, "s1", "v1")
    assert e.value.code == expected and not lib.calls


async def test_excluded_passages_are_not_judged() -> None:
    lib = Library(passage(), passage("p2", clause_ref=None, text="", included=False))
    await submit_version(lib, "s1", "v1")


async def test_unknown_version() -> None:
    with pytest.raises(LibraryError) as e:
        await submit_version(Library(), "s1", "nope")
    assert e.value.code == "not_found"


async def test_edited_text_is_embedded_again_or_not_saved() -> None:
    lib = Library()
    await edit_passage(lib, FakeGateway(), "s1", "v1", "p1", {"text": "New words."})
    assert lib.calls[0][2]["embedding"]
    await edit_passage(lib, FakeGateway(), "s1", "v1", "p1", {"included": False})
    assert "embedding" not in lib.calls[1][2]

    class Down(FakeGateway):
        async def embed(self, texts: list[str]) -> list[list[float]]:
            raise GatewayError("down")

    with pytest.raises(LibraryError) as e:
        await edit_passage(lib, Down(), "s1", "v1", "p1", {"text": "x"})
    assert e.value.code == "embedding_unavailable" and len(lib.calls) == 2


async def test_attach_file() -> None:
    lib = Library()
    assert await attach_file(lib, "s1", "v1", b"%PDF-1.7 x", put=lambda d: "key1") == "job1"
    assert lib.calls[0][2] == "key1" and len(lib.calls[0][1]) == 64
    for data in (b"", b"not a pdf"):
        with pytest.raises(LibraryError):
            await attach_file(lib, "s1", "v1", data, put=lambda d: "key1")
