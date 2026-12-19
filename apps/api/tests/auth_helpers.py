"""Shared test helpers for the Slice 4 auth tests: an in-memory auth store that mimics PgAuthStore,
a controllable clock, settings and app builders. Fake data only (documented fixture numbers)."""

import io
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI
from guidance_api.documents import DocumentDeps, get_document_deps
from guidance_api.private_app import create_private_app
from guidance_auth import InMemoryOtpSender
from guidance_core import Settings
from guidance_db import (
    RequestCounts,
    SessionRow,
    SessionTimes,
    UserRow,
    VerifyCounts,
    VerifyOutcome,
)
from guidance_documents import UploadLimits
from pypdf import PdfWriter

# Documented fixture range: obviously fake, never sent through any real sender.
PHONE_A = "+919999000001"
PHONE_B = "+919999000002"
PHONE_C = "+919999000003"
ORIGIN = "http://localhost:3000"
CSRF = {"X-Requested-With": "guidance", "Origin": ORIGIN}
CONSENT = {"version": "dev-unreviewed-0", "accepted": True}
T0 = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {"env": "test", "otp_sender": "memory", "allow_stub_identity": False}
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


@dataclass
class _Challenge:
    phone_hash: str
    salt: bytes
    code_hash: str
    created_at: datetime
    expires_at: datetime
    ip_hash: str | None
    max_attempts: int
    attempts: int = 0
    consumed: bool = False
    locked: bool = False
    last_attempt_at: datetime | None = None


@dataclass
class _Session:
    row: SessionRow
    token_hash: str


@dataclass
class FakeAuthStore:
    challenges: list[_Challenge] = field(default_factory=list)
    users: dict[str, dict[str, Any]] = field(default_factory=dict)  # phone_hash -> row
    sessions: dict[str, _Session] = field(default_factory=dict)
    audit: list[tuple[str, str | None, str | None, str, datetime | None]] = field(
        default_factory=list
    )
    fail: bool = False

    def _boom(self) -> None:
        if self.fail:
            raise RuntimeError("db password hunter2 +919999000001")

    async def create_challenge(
        self,
        phone_hash: str,
        salt: bytes,
        code_hash: str,
        expires_at: datetime,
        ip_hash: str | None,
        *,
        max_attempts: int = 5,
        now: datetime | None = None,
    ) -> str:
        self._boom()
        self.challenges.append(
            _Challenge(
                phone_hash, salt, code_hash, now or datetime.now(UTC), expires_at, ip_hash,
                max_attempts,
            )
        )  # fmt: skip
        return f"otp_{len(self.challenges)}"

    async def verify_challenge(
        self, phone_hash: str, check: Callable[[bytes, str], bool], now: datetime
    ) -> VerifyOutcome:
        self._boom()
        rows = [c for c in self.challenges if c.phone_hash == phone_hash and not c.consumed]
        if not rows:
            return VerifyOutcome.BAD
        c = max(rows, key=lambda r: r.created_at)
        if c.locked or c.attempts >= c.max_attempts:
            return VerifyOutcome.LOCKED
        if c.expires_at <= now:
            return VerifyOutcome.EXPIRED
        if check(c.salt, c.code_hash):
            c.consumed = True
            return VerifyOutcome.OK
        c.attempts += 1
        c.last_attempt_at = now
        c.locked = c.attempts >= c.max_attempts
        return VerifyOutcome.BAD

    async def get_or_create_user(
        self, phone_hash: str, consent_version: str | None, *, now: datetime | None = None
    ) -> UserRow:
        self._boom()
        existing = self.users.get(phone_hash)
        if existing is not None:
            return UserRow(
                existing["id"], False, existing["cv"], existing["ca"], existing["deleted"]
            )
        uid = f"usr_{uuid.uuid4().hex[:12]}"
        self.users[phone_hash] = {
            "id": uid, "cv": consent_version,
            "ca": now if consent_version else None, "deleted": None,
        }  # fmt: skip
        return UserRow(uid, True, consent_version, now if consent_version else None, None)

    def _phone_of(self, user_id: str) -> str | None:
        for ph, u in self.users.items():
            if u["id"] == user_id:
                return ph
        return None

    async def begin_erasure(self, user_id: str, now: datetime) -> None:
        self._boom()
        ph = self._phone_of(user_id)
        if ph is not None and self.users[ph]["deleted"] is None:
            self.users[ph]["deleted"] = now
        for s in self.sessions.values():
            if s.row.user_id == user_id and s.row.revoked_at is None:
                s.row = replace(s.row, revoked_at=now)

    async def erase_user(self, user_id: str, *, now: datetime | None = None) -> None:
        self._boom()
        ph = self._phone_of(user_id)
        self.sessions = {k: v for k, v in self.sessions.items() if v.row.user_id != user_id}
        if ph is not None:
            self.challenges = [c for c in self.challenges if c.phone_hash != ph]
            del self.users[ph]
        self.audit.append(("account_deleted", user_id, None, "ok", now))

    async def create_session(
        self,
        user_id: str,
        token_hash: str,
        times: SessionTimes,
        ip_hash: str | None,
        *,
        user_agent_hash: str | None = None,
    ) -> str:
        self._boom()
        sid = f"ses_{uuid.uuid4().hex[:12]}"
        row = SessionRow(
            sid, user_id, times.created_at, times.verified_at, times.created_at,
            times.idle_expires_at, times.absolute_expires_at, None,
        )  # fmt: skip
        self.sessions[sid] = _Session(row, token_hash)
        return sid

    async def resolve_session(self, token_hash: str, now: datetime) -> SessionRow | None:
        self._boom()
        for s in self.sessions.values():
            r = s.row
            if (
                s.token_hash == token_hash
                and r.revoked_at is None
                and r.idle_expires_at > now
                and r.absolute_expires_at > now
                and self._phone_of(r.user_id) is not None
            ):
                ph = self._phone_of(r.user_id)
                assert ph is not None
                if self.users[ph]["deleted"] is None:
                    return r
        return None

    async def touch_session(
        self, session_id: str, now: datetime, idle_expires_at: datetime
    ) -> None:
        s = self.sessions[session_id]
        self.touches = getattr(self, "touches", 0) + 1
        s.row = replace(
            s.row,
            last_seen_at=now,
            idle_expires_at=min(idle_expires_at, s.row.absolute_expires_at),
        )

    async def revoke_session(self, session_id: str, *, now: datetime | None = None) -> None:
        s = self.sessions.get(session_id)
        if s is not None and s.row.revoked_at is None:
            s.row = replace(s.row, revoked_at=now or datetime.now(UTC))

    async def revoke_all(self, user_id: str, *, now: datetime | None = None) -> int:
        n = 0
        for s in self.sessions.values():
            if s.row.user_id == user_id and s.row.revoked_at is None:
                s.row = replace(s.row, revoked_at=now or datetime.now(UTC))
                n += 1
        return n

    async def request_counts(
        self, phone_hash: str, ip_hash: str | None, now: datetime
    ) -> RequestCounts:
        self._boom()
        mine = [c for c in self.challenges if c.phone_hash == phone_hash]
        hour = now - timedelta(hours=1)
        return RequestCounts(
            last_request_at=max((c.created_at for c in mine), default=None),
            number_last_hour=sum(1 for c in mine if c.created_at > hour),
            ip_last_hour=sum(
                1
                for c in self.challenges
                if ip_hash and c.ip_hash == ip_hash and c.created_at > hour
            ),
            global_last_day=sum(
                1 for c in self.challenges if c.created_at > now - timedelta(days=1)
            ),
        )

    async def verify_counts(
        self, phone_hash: str, ip_hash: str | None, now: datetime
    ) -> VerifyCounts:
        self._boom()
        hour = now - timedelta(hours=1)
        mine = [
            c for c in self.challenges
            if c.phone_hash == phone_hash and c.last_attempt_at and c.last_attempt_at > hour
        ]  # fmt: skip
        ip_n = sum(
            1
            for ev, _u, ip, _o, at in self.audit
            if ip_hash and ip == ip_hash and ev in ("otp_verified", "otp_failed")
            and at is not None and at > now - timedelta(minutes=15)
        )  # fmt: skip
        return VerifyCounts(
            number_failed_last_hour=sum(c.attempts for c in mine),
            number_last_failure_at=max(
                (c.last_attempt_at for c in mine if c.last_attempt_at), default=None
            ),
            ip_attempts_last_15_min=ip_n,
        )

    async def append_audit(
        self,
        event: str,
        user_id: str | None,
        ip_hash: str | None,
        outcome: str,
        *,
        at: datetime | None = None,
    ) -> None:
        self._boom()
        self.audit.append((event, user_id, ip_hash, outcome, at))


Rows = list[dict[str, Any]]


class FakeStore:
    """Minimal document store for erasure/route tests (same shape the document routes use)."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    async def create(self, user_id: str, doc: dict[str, Any]) -> dict[str, Any]:
        row = {**doc, "id": uuid.uuid4().hex, "owner_user_id": user_id, "error_code": None,
               "created_at": datetime.now(UTC)}  # fmt: skip
        self.rows[row["id"]] = row
        return dict(row)

    async def get(self, user_id: str, doc_id: str) -> dict[str, Any] | None:
        row = self.rows.get(doc_id)
        return dict(row) if row and row["owner_user_id"] == user_id else None

    async def list(self, user_id: str) -> Rows:
        return [dict(r) for r in self.rows.values() if r["owner_user_id"] == user_id]

    async def delete(self, user_id: str, doc_id: str) -> bool:
        if await self.get(user_id, doc_id) is None:
            return False
        del self.rows[doc_id]
        return True

    async def set_status(
        self, user_id: str, doc_id: str, status: str, error_code: str | None = None
    ) -> bool:
        return False

    async def get_pages(self, user_id: str, doc_id: str) -> Rows:
        return []

    async def get_field_states(self, user_id: str, doc_id: str) -> Rows:
        return []

    async def add_confirmation(
        self,
        user_id: str,
        doc_id: str,
        name: str,
        action: str,
        value: str | None,
        expected_version: int,
    ) -> dict[str, Any]:
        raise LookupError

    async def get_history(self, user_id: str, doc_id: str, name: str) -> Rows:
        return []


class FakeQueue:
    async def enqueue(self, user_id: str, doc_id: str, *, mark_queued: bool = False) -> str:
        return "job"

    async def has_open_job(self, user_id: str, doc_id: str) -> bool:
        return False


class FakeBlobs:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}

    def put(self, data: bytes) -> str:
        key = uuid.uuid4().hex * 2
        self.data[key] = data
        return key

    def get(self, key: str) -> bytes:
        return self.data[key]

    def delete(self, key: str) -> None:
        self.data.pop(key, None)


def tiny_pdf(pages: int = 1) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


@dataclass
class Rig:
    app: FastAPI
    store: FakeAuthStore
    sender: InMemoryOtpSender
    clock: FakeClock
    docs: FakeStore
    blobs: FakeBlobs

    def client(self, **kw: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("203.0.113.5", 50000)),
            base_url="http://t",
            **kw,
        )


def make_rig(**setting_overrides: Any) -> Rig:
    store, sender, clock = FakeAuthStore(), InMemoryOtpSender(), FakeClock()
    docs, blobs = FakeStore(), FakeBlobs()
    app = create_private_app(
        settings=make_settings(**setting_overrides),
        auth_store=store,
        sender=sender,
        clock=clock,
    )
    deps = DocumentDeps(docs, FakeQueue(), blobs, UploadLimits(max_bytes=5000, max_pages=3))
    app.dependency_overrides[get_document_deps] = lambda: deps
    return Rig(app, store, sender, clock, docs, blobs)


async def login(
    rig: Rig, c: httpx.AsyncClient, phone: str = PHONE_A, *, native: bool = False
) -> httpx.Response:
    """request -> read the code from the in-memory sender -> verify (with consent)."""
    r = await c.post("/v1/auth/otp/request", json={"phone": phone})
    assert r.status_code == 202
    code = rig.sender.last_code(phone)
    assert code is not None
    headers = {"X-Client": "native"} if native else {}
    return await c.post(
        "/v1/auth/otp/verify",
        json={"phone": phone, "code": code, "consent": CONSENT},
        headers=headers,
    )


def stub_app() -> FastAPI:
    """Private app with the development identity stub explicitly enabled (existing route tests)."""
    return create_private_app(
        settings=make_settings(allow_stub_identity=True),
        auth_store=FakeAuthStore(),
        sender=InMemoryOtpSender(),
    )
