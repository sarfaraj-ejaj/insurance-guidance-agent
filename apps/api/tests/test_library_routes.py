"""Library (staff) app routes with in-memory fakes. Invented accounts and text only."""

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from auth_helpers import FakeBlobs, make_settings, tiny_pdf
from fastapi import FastAPI
from guidance_api.library_app import create_library_app
from guidance_api.library_runtime import STAFF_COOKIE, checked_blob_dir
from guidance_auth import hash_password, new_totp_secret, totp_code, totp_secret_base32
from guidance_core import SettingsError
from guidance_db.library_store import LibraryError
from guidance_llm import FakeGateway

PASSWORD = "correct horse battery staple 42"
SECRET = new_totp_secret()
HASH = hash_password(PASSWORD)
START = datetime(2044, 1, 1, 12, 0, tzinfo=UTC)
ORIGIN = "http://localhost:8002"
CSRF = {"X-Requested-With": "guidance", "Origin": ORIGIN}
CANARY = "zebrafinch"


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


class Staff:
    """In-memory ``PgStaffStore``; the secret is stored as base32 text, as the database does."""

    def __init__(self) -> None:
        self.rows = {
            name: {
                "id": f"s-{name}", "username": name, "display_name": name.title(), "role": role,
                "password_hash": HASH, "totp_secret": totp_secret_base32(SECRET),
                "totp_last_step": None, "failed_attempts": 0, "locked_until": None,
            }
            for name, role in (("asha", "preparer"), ("ravi", "approver"))
        }  # fmt: skip
        self.sessions: dict[str, dict[str, Any]] = {}

    def _by_id(self, staff_id: str) -> dict[str, Any]:
        return next(r for r in self.rows.values() if r["id"] == staff_id)

    async def get_by_username(self, username: str) -> dict[str, Any] | None:
        row = self.rows.get(username)
        return dict(row) if row else None

    async def record_failure(self, staff_id: str, *, lock_after: int, lock_until: datetime) -> Any:
        row = self._by_id(staff_id)
        row["failed_attempts"] += 1
        if row["failed_attempts"] >= lock_after:
            row["locked_until"] = lock_until
        return row["locked_until"]

    async def record_success(self, staff_id: str) -> None:
        self._by_id(staff_id).update(failed_attempts=0, locked_until=None)

    async def accept_totp_step(self, staff_id: str, step: int) -> bool:
        row = self._by_id(staff_id)
        if row["totp_last_step"] is not None and row["totp_last_step"] >= step:
            return False
        row["totp_last_step"] = step
        return True

    async def record_login(self, staff_id: str | None, outcome: str) -> None:
        pass

    async def create_session(
        self, staff_id: str, token_hash: str, *, idle_expires_at: datetime,
        absolute_expires_at: datetime,
    ) -> str:  # fmt: skip
        row = self._by_id(staff_id)
        sid = uuid.uuid4().hex
        self.sessions[token_hash] = {
            "id": sid, "staff_id": staff_id, "role": row["role"],
            "display_name": row["display_name"], "idle_expires_at": idle_expires_at,
            "absolute_expires_at": absolute_expires_at,
        }  # fmt: skip
        return sid

    async def resolve_session(self, token_hash: str, now: datetime) -> dict[str, Any] | None:
        row = self.sessions.get(token_hash)
        if row is None or row["idle_expires_at"] <= now or row["absolute_expires_at"] <= now:
            return None
        return dict(row)

    async def touch_session(
        self, session_id: str, now: datetime, idle_expires_at: datetime
    ) -> None:
        for row in self.sessions.values():
            if row["id"] == session_id:
                row["idle_expires_at"] = idle_expires_at

    async def revoke_session(self, session_id: str, now: datetime) -> None:
        self.sessions = {k: v for k, v in self.sessions.items() if v["id"] != session_id}


class Store:
    """In-memory ``PgLibraryStore`` with just enough behaviour for the routes."""

    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []
        self.versions: dict[str, dict[str, Any]] = {}
        self.passages: dict[str, list[dict[str, Any]]] = {}
        self.calls: list[tuple[Any, ...]] = []
        self.error: str | None = None

    def _check(self) -> None:
        if self.error:
            raise LibraryError(self.error)

    async def create_document(self, staff_id: str, document: Mapping[str, Any]) -> str:
        self._check()
        row = {"id": "doc1", "line_of_business": None, "created_by": staff_id,
               "created_at": START, **document}  # fmt: skip
        self.documents.append(row)
        return row["id"]

    async def list_documents(self, staff_id: str) -> list[dict[str, Any]]:
        return [dict(d) for d in self.documents]

    async def create_version(
        self, staff_id: str, document_id: str, version: Mapping[str, Any]
    ) -> str:
        self._check()
        vid = f"v{len(self.versions) + 1}"
        self.versions[vid] = {
            "id": vid, "document_id": document_id, "reference_no": None, "issued_on": None,
            "effective_from": None, "declared_effective_to": None, "effective_to": None,
            "commencement_quote": None, "commencement_page": None, "language": "en",
            "source_url": None, "licence_basis": None, "file_sha256": None, "blob_key": None,
            "state": "draft", "revision": 1, "content_hash": None, "prepared_by": staff_id,
            "approved_by": None, "restore_pending": False, "created_at": START,
            "submitted_at": None, "approved_at": None, "withdrawn_at": None,
            "review_due": None, "supersedes_version_id": None, **version,
        }  # fmt: skip
        self.passages[vid] = [
            {
                "id": f"{document_id}.{vid}.1.0", "version_id": vid, "position": 0,
                "clause_ref": "1.", "page": 1, "heading": "Lanterns",
                "text": f"An insurer is to light a {CANARY} lantern.", "reading_text": None,
                "text_source": "text_layer", "quality": "good", "included": True,
                "amendment_pending": False, "effective_from": None, "embedding_missing": False,
                "edited_by": None, "checked_by": None,
            }
        ]  # fmt: skip
        return vid

    async def get_version(self, staff_id: str, version_id: str) -> dict[str, Any] | None:
        row = self.versions.get(version_id)
        return dict(row) if row else None

    async def list_versions(self, staff_id: str, document_id: str) -> list[dict[str, Any]]:
        return [dict(v) for v in self.versions.values() if v["document_id"] == document_id]

    async def queue(self, staff_id: str, states: Sequence[str]) -> list[dict[str, Any]]:
        return [dict(v) for v in self.versions.values() if v["state"] in states]

    async def overdue_reviews(self, staff_id: str) -> list[dict[str, Any]]:
        return []

    async def list_passages(self, staff_id: str, version_id: str) -> list[dict[str, Any]]:
        return [dict(p) for p in self.passages.get(version_id, [])]

    async def get_passage(
        self, staff_id: str, version_id: str, passage_id: str
    ) -> dict[str, Any] | None:
        return next(
            (dict(p) for p in self.passages.get(version_id, []) if p["id"] == passage_id), None
        )

    async def edit_passage(
        self, staff_id: str, version_id: str, passage_id: str, changes: Mapping[str, Any]
    ) -> None:
        self._check()
        self.calls.append(("edit", passage_id, dict(changes)))
        for p in self.passages[version_id]:
            if p["id"] == passage_id:
                p.update({k: v for k, v in changes.items() if k != "embedding"})

    async def update_version(
        self, staff_id: str, version_id: str, changes: Mapping[str, Any]
    ) -> None:
        self._check()
        self.versions[version_id].update(changes)

    async def set_dates(self, staff_id: str, version_id: str, **dates: Any) -> None:
        self._check()
        self.calls.append(("dates", version_id, dates))
        self.versions[version_id]["effective_from"] = dates["effective_from"]

    async def set_file(
        self, staff_id: str, version_id: str, file_sha256: str, blob_key: str
    ) -> str:
        self._check()
        self.versions[version_id].update(file_sha256=file_sha256, blob_key=blob_key)
        return "job1"

    async def submit(
        self, staff_id: str, version_id: str, content_hash: str, revision: int
    ) -> None:
        self._check()
        self.versions[version_id].update(state="submitted", content_hash=content_hash)

    async def publish(self, staff_id: str, version_id: str, content_hash: str) -> None:
        self._check()
        self.calls.append(("publish", staff_id, version_id, content_hash))

    async def mark_checked(
        self, staff_id: str, version_id: str, passage_ids: Sequence[str], checked: bool = True
    ) -> None:
        self._check()
        self.calls.append(("checked", staff_id, list(passage_ids), checked))

    async def return_version(self, staff_id: str, version_id: str, reason_code: str) -> None:
        self._check()
        self.calls.append(("return", version_id, reason_code))

    async def withdraw(self, staff_id: str, version_id: str, reason_code: str) -> None:
        self._check()
        self.calls.append(("withdraw", version_id, reason_code))

    async def restore(self, staff_id: str, version_id: str) -> None:
        self._check()
        self.calls.append(("restore", version_id))

    async def history(self, staff_id: str, document_id: str) -> dict[str, Any]:
        return {"versions": await self.list_versions(staff_id, document_id), "events": []}

    async def audit(
        self, staff_id: str, *, limit: int = 100, before_id: int | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append(("audit", limit, before_id))
        return [
            {"id": 1, "at": START, "staff_id": staff_id, "action": "login_ok",
             "document_id": None, "version_id": None, "content_hash": None, "reason_code": None}
        ]  # fmt: skip


class Rig:
    def __init__(self) -> None:
        self.clock, self.staff, self.store, self.blobs = Clock(), Staff(), Store(), FakeBlobs()
        self.app: FastAPI = create_library_app(
            settings=make_settings(),
            store=self.store,
            staff_store=self.staff,
            blobs=self.blobs,
            gateway=FakeGateway(),
            clock=self.clock,
        )

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 5000)),
            base_url="https://localhost",  # the cookie is Secure
        )

    async def login(self, c: httpx.AsyncClient, user: str = "asha") -> httpx.Response:
        self.clock.now += timedelta(seconds=60)  # a fresh TOTP step each time
        return await c.post(
            "/library/auth/login",
            json={
                "username": user,
                "password": PASSWORD,
                "code": totp_code(SECRET, self.clock.now),
            },
            headers=CSRF,
        )


async def make_version(c: httpx.AsyncClient) -> str:
    r = await c.post(
        "/library/documents",
        json={"title": "Invented Circular", "publisher": "Fictional Insurance Authority",
              "kind": "circular", "temporal_basis": "current"},
        headers=CSRF,
    )  # fmt: skip
    assert r.status_code == 201, r.text
    r = await c.post(f"/library/documents/{r.json()['id']}/versions", json={}, headers=CSRF)
    assert r.status_code == 201, r.text
    return r.json()["id"]


@pytest.fixture
def rig() -> Rig:
    return Rig()


# ---- sign-in ----------------------------------------------------------------------------------


async def test_login_sets_a_strict_host_cookie_and_returns_no_token(rig: Rig) -> None:
    async with rig.client() as c:
        r = await rig.login(c)
        assert r.status_code == 200
        assert r.json()["role"] == "preparer"
        assert "gst_" not in r.text
        cookie = r.headers["set-cookie"].lower()
        assert cookie.startswith(STAFF_COOKIE.lower() + "=gst_")
        for flag in ("httponly", "secure", "samesite=strict", "path=/"):
            assert flag in cookie
        assert r.headers["cache-control"] == "no-store"
        me = await c.get("/library/auth/session")
        assert me.status_code == 200 and me.json()["display_name"] == "Asha"


@pytest.mark.parametrize("field", ["username", "password", "code"])
async def test_every_login_failure_is_the_same_401(rig: Rig, field: str) -> None:
    body = {"username": "asha", "password": PASSWORD, "code": totp_code(SECRET, START)}
    body[field] = "000000" if field == "code" else "nobody-or-wrong"
    async with rig.client() as c:
        r = await c.post("/library/auth/login", json=body, headers=CSRF)
    assert r.status_code == 401
    assert r.json()["type"] == "urn:guidance:error:login_failed"
    assert "set-cookie" not in r.headers


@pytest.mark.parametrize("headers", [{}, {"X-Requested-With": "guidance"},
                                     {**CSRF, "Origin": "http://localhost:3999"}])  # fmt: skip
async def test_login_and_writes_need_the_csrf_header_and_origin(
    rig: Rig, headers: dict[str, str]
) -> None:
    async with rig.client() as c:
        body = {"username": "asha", "password": PASSWORD, "code": "000000"}
        r = await c.post("/library/auth/login", json=body, headers=headers)
        assert r.status_code == 403 and r.json()["type"] == "urn:guidance:error:csrf_failed"
        await rig.login(c)
        assert (await c.get("/library/documents")).status_code == 200  # reads need no header
        r = await c.post("/library/versions/v1/submit", headers=headers)
        assert r.status_code == 403
    assert rig.store.calls == []


async def test_customer_credentials_do_not_open_the_library(rig: Rig) -> None:
    async with rig.client() as c:
        for headers in (
            {"Cookie": "__Host-guidance_session=gs_abc"},
            {"Cookie": f"{STAFF_COOKIE}=gs_abc"},
            {"Authorization": "Bearer gst_abc"},
            {"X-Test-User-Id": "user-a"},
        ):
            r = await c.get("/library/documents", headers=headers)
            assert r.status_code == 401, headers


async def test_logout_ends_the_session(rig: Rig) -> None:
    async with rig.client() as c:
        await rig.login(c)
        token = c.cookies[STAFF_COOKIE]
        assert (await c.post("/library/auth/logout", headers=CSRF)).status_code == 204
        r = await c.get("/library/documents", headers={"Cookie": f"{STAFF_COOKIE}={token}"})
        assert r.status_code == 401


async def test_an_idle_session_expires(rig: Rig) -> None:
    async with rig.client() as c:
        await rig.login(c)
        rig.clock.now += timedelta(minutes=31)
        assert (await c.get("/library/documents")).status_code == 401


async def test_one_staff_auth_per_app(rig: Rig) -> None:
    async with rig.client() as c:
        await rig.login(c)
        first = rig.app.state.library.staff_auth
        await rig.login(c, "ravi")
    assert rig.app.state.library.staff_auth is first


# ---- preparing and reviewing ------------------------------------------------------------------


async def test_every_route_needs_a_session(rig: Rig) -> None:
    async with rig.client() as c:
        for path, methods in rig.app.openapi()["paths"].items():
            if path in ("/healthz", "/library/auth/login"):
                continue
            url = path.replace("{version_id}", "v1").replace("{document_id}", "d1")
            url = url.replace("{passage_id}", "p1")
            for method in methods:
                r = await c.request(method.upper(), url, headers=CSRF, json={})
                assert r.status_code == 401, (method, path, r.status_code)


async def test_document_and_version_flow(rig: Rig) -> None:
    async with rig.client() as c:
        await rig.login(c)
        vid = await make_version(c)
        docs = (await c.get("/library/documents")).json()["documents"]
        assert docs[0]["title"] == "Invented Circular"

        r = await c.put(
            f"/library/versions/{vid}",
            json={
                "reference_no": "FIA/1",
                "source_url": "https://example.invalid/c1",
                "dates": {
                    "effective_from": "2043-01-01",
                    "effective_to": None,
                    "commencement_quote": "In force from 2043.",
                    "commencement_page": 1,
                },
            },  # fmt: skip
            headers=CSRF,
        )
        assert r.status_code == 200, r.text
        assert r.json()["reference_no"] == "FIA/1"
        assert rig.store.calls[-1][2]["effective_from"] == date(2043, 1, 1)

        got = (await c.get(f"/library/versions/{vid}")).json()
        assert got["content_hash"] and got["passages"][0]["clause_ref"] == "1."
        assert "blob_key" not in got["version"]

        pid = got["passages"][0]["id"]
        url = f"/library/versions/{vid}/passages/{pid}"
        assert (await c.get(url)).json()["page"] == 1
        r = await c.put(url, json={"text": "An insurer is to trim the lantern."}, headers=CSRF)
        assert r.status_code == 200 and r.json()["text"].endswith("trim the lantern.")
        sent = rig.store.calls[-1][2]
        assert set(sent) == {"text", "embedding"}  # only what was named, re-embedded

        r = await c.post(f"/library/versions/{vid}/submit", headers=CSRF)
        assert r.status_code == 200
        digest = r.json()["content_hash"]

    async with rig.client() as c:
        await rig.login(c, "ravi")
        r = await c.post(
            f"/library/versions/{vid}/checked", json={"passage_ids": [pid]}, headers=CSRF
        )
        assert r.status_code == 204
        r = await c.post(
            f"/library/versions/{vid}/approve", json={"content_hash": "0" * 64}, headers=CSRF
        )
        assert r.status_code == 409
        assert r.json()["type"] == "urn:guidance:error:stale_content"
        r = await c.post(
            f"/library/versions/{vid}/approve", json={"content_hash": digest}, headers=CSRF
        )
        assert r.status_code == 204, r.text
        assert rig.store.calls[-1] == ("publish", "s-ravi", vid, digest)
        for verb in ("return", "withdraw"):
            r = await c.post(
                f"/library/versions/{vid}/{verb}", json={"reason_code": "typo"}, headers=CSRF
            )
            assert r.status_code == 204
            assert rig.store.calls[-1] == (verb, vid, "typo")
        assert (await c.post(f"/library/versions/{vid}/restore", headers=CSRF)).status_code == 204


async def test_reads_queue_history_diff_and_audit(rig: Rig) -> None:
    async with rig.client() as c:
        await rig.login(c)
        first = await make_version(c)
        second = (await c.post("/library/documents/doc1/versions", json={}, headers=CSRF)).json()
        rig.store.versions[first].update(state="approved", effective_from=date(2042, 1, 1))
        queue = (await c.get("/library/queue?state=draft")).json()["versions"]
        assert [v["id"] for v in queue] == [second["id"]]
        assert (await c.get("/library/queue?state=bogus")).status_code == 422
        assert (await c.get("/library/overdue")).json() == {"versions": []}
        history = (await c.get("/library/documents/doc1/history")).json()
        assert len(history["versions"]) == 2
        diff = (await c.get(f"/library/versions/{second['id']}/diff")).json()
        assert diff["previous_version_id"] == first
        assert diff["previous"][0]["version_id"] == first
        assert diff["current"][0]["version_id"] == second["id"]
        audit = (await c.get("/library/audit?limit=5&before_id=9")).json()["events"]
        assert audit[0]["action"] == "login_ok"
        assert rig.store.calls[-1] == ("audit", 5, 9)
        assert (await c.get("/library/audit?limit=100000")).status_code == 422
        assert (await c.get("/library/versions/nope")).status_code == 404
        assert (await c.get("/library/versions/nope/diff")).status_code == 404


@pytest.mark.parametrize(
    ("code", "status"),
    [("same_person", 409), ("unchecked_pages", 409), ("overlap", 409), ("wrong_state", 409),
     ("not_allowed", 403), ("not_found", 404), ("invalid", 422)],
)  # fmt: skip
async def test_library_errors_carry_the_code(rig: Rig, code: str, status: int) -> None:
    async with rig.client() as c:
        await rig.login(c)
        rig.store.error = code
        r = await c.post("/library/versions/v1/restore", headers=CSRF)
    assert r.status_code == status
    assert r.json()["type"] == f"urn:guidance:error:{code}"


@pytest.mark.parametrize(
    "body",
    [
        {"title": "t", "publisher": "p", "kind": "act", "temporal_basis": "current"},
        {"title": "", "publisher": "p", "kind": "circular", "temporal_basis": "current"},
        {"title": "t", "publisher": "p", "kind": "circular", "temporal_basis": "current",
         "extra": CANARY},
    ],
)  # fmt: skip
async def test_bad_document_bodies_are_refused_without_echo(rig: Rig, body: Any) -> None:
    async with rig.client() as c:
        await rig.login(c)
        r = await c.post("/library/documents", json=body, headers=CSRF)
    assert r.status_code == 422 and CANARY not in r.text


async def test_source_url_must_be_http(rig: Rig) -> None:
    async with rig.client() as c:
        await rig.login(c)
        r = await c.post(
            "/library/documents/doc1/versions",
            json={"source_url": "javascript:alert(1)"},
            headers=CSRF,
        )
    assert r.status_code == 422


# ---- the file ---------------------------------------------------------------------------------


async def test_upload_and_view_the_file(rig: Rig) -> None:
    data = tiny_pdf()
    async with rig.client() as c:
        await rig.login(c)
        vid = await make_version(c)
        assert (await c.get(f"/library/versions/{vid}/file")).status_code == 404
        r = await c.put(f"/library/versions/{vid}/file", content=data, headers=CSRF)
        assert r.status_code == 202 and r.json() == {"job_id": "job1"}
        assert list(rig.blobs.data.values()) == [data]
        r = await c.get(f"/library/versions/{vid}/file")
        assert r.content == data
        assert r.headers["content-type"] == "application/pdf"
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["cache-control"] == "no-store"


async def test_upload_is_bounded(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    from guidance_api import library
    from guidance_ingestion import LIBRARY_LIMITS

    assert library.max_upload_bytes() == LIBRARY_LIMITS.max_bytes
    monkeypatch.setattr(library, "max_upload_bytes", lambda: 100)
    async with rig.client() as c:
        await rig.login(c)
        vid = await make_version(c)
        r = await c.put(f"/library/versions/{vid}/file", content=tiny_pdf(), headers=CSRF)
    assert r.status_code == 422 and r.json()["type"] == "urn:guidance:error:too_large"
    assert rig.blobs.data == {}


async def test_refused_uploads_leave_no_blob(rig: Rig) -> None:
    async with rig.client() as c:
        await rig.login(c)
        vid = await make_version(c)
        url = f"/library/versions/{vid}/file"
        assert (await c.put(url, content=b"not a pdf", headers=CSRF)).status_code == 422
        rig.store.error = "wrong_state"
        assert (await c.put(url, content=tiny_pdf(), headers=CSRF)).status_code == 409
        missing = "/library/versions/nope/file"
        assert (await c.put(missing, content=tiny_pdf(), headers=CSRF)).status_code == 404
        await rig.login(c, "ravi")
        assert (await c.put(url, content=tiny_pdf(), headers=CSRF)).status_code == 403
    assert rig.blobs.data == {}


def test_library_blobs_must_be_outside_the_repository(tmp_path: Path) -> None:
    assert checked_blob_dir(str(tmp_path / "blobs")) == (tmp_path / "blobs").resolve()
    (tmp_path / ".git").mkdir()
    with pytest.raises(SettingsError):
        checked_blob_dir(str(tmp_path / "data" / "blobs"))


async def test_nothing_logs_content_or_credentials(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    async with rig.client() as c:
        await rig.login(c)
        vid = await make_version(c)
        await c.get(f"/library/versions/{vid}")
        await c.post(f"/library/versions/{vid}/submit", headers=CSRF)
    for secret in (CANARY, PASSWORD, "gst_", totp_secret_base32(SECRET)):
        assert secret not in caplog.text
