"""Real-session helpers for the db-marked evals (Slice 4).

Builds the private app on the real stores (app role for private data, auth role for identity), a
throwaway database, an in-memory OTP sender and a controllable clock, and logs users in through
``/v1/auth/otp/request`` + ``/verify`` exactly as a client would. Fake data only: the phone numbers
come from a documented fixture range and are never sent through any real sender.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from dbsupport import Stack
from guidance_api.documents import DocumentDeps, get_document_deps
from guidance_api.private_app import create_private_app
from guidance_api.private_chat import get_private_chat_deps
from guidance_auth import InMemoryOtpSender
from guidance_core import Settings
from guidance_db import PgAuthStore, auth_engine
from guidance_db.urls import derive_auth_url
from guidance_orchestration.private_chat import PrivateDeps
from sqlalchemy import Engine, create_engine, text

DEFAULT_IP = "203.0.113.9"  # documentation range (RFC 5737)
PDF = {"Content-Type": "application/pdf"}


def fake_phone(n: int) -> str:
    """+91 9999 xxxxxx: a fixture range, assumed fake (not guaranteed unassigned), never sent."""
    return f"+919999{n:06d}"


def fake_ip(n: int) -> str:
    return f"198.51.{(n // 250) % 250}.{n % 250 + 1}"  # documentation range (RFC 5737)


class MutableClock:
    """Starts at the real current time (so database defaults stay consistent) and only moves
    when told to."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


def make_settings(owner_url: str, **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "env": "test",
        "otp_sender": "memory",
        "allow_stub_identity": False,
        "auth_database_url": derive_auth_url(owner_url),
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


def wrong_code(code: str, offset: int = 1) -> str:
    return f"{(int(code) + offset) % 10**6:06d}"


@dataclass(frozen=True)
class Login:
    user_id: str
    token: str
    phone: str

    @property
    def h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


@dataclass
class SeenResponse:
    method: str
    path: str
    status: int
    headers: list[tuple[str, str]]
    body: bytes

    @property
    def text(self) -> str:
        return (
            self.body.decode("utf-8", "replace")
            + "\n"
            + "\n".join(f"{k}: {v}" for k, v in self.headers)
        )


@dataclass
class AuthRig:
    """The private app on real stores. ``store_factory`` lets a test swap in a deliberately
    broken auth store; ``overrides`` go to Settings (limits, env, stub flag)."""

    stack: Stack
    owner_url: str
    store_factory: Callable[[Engine], PgAuthStore] = PgAuthStore
    overrides: dict[str, Any] = field(default_factory=dict)
    sender: InMemoryOtpSender = field(default_factory=InMemoryOtpSender)
    clock: MutableClock = field(default_factory=MutableClock)
    seen: list[SeenResponse] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.auth_engine = auth_engine(derive_auth_url(self.owner_url))
        self.owner_engine = create_engine(self.owner_url)
        self.settings = make_settings(self.owner_url, **self.overrides)
        self.app = create_private_app(
            settings=self.settings,
            auth_store=self.store_factory(self.auth_engine),
            sender=self.sender,
            clock=self.clock,
        )
        docs = DocumentDeps(self.stack.docs, self.stack.queue, self.stack.blobs)
        self.app.dependency_overrides[get_document_deps] = lambda: docs

    def set_chat(self, deps: PrivateDeps) -> None:
        self.app.dependency_overrides[get_private_chat_deps] = lambda: deps

    async def _record(self, resp: httpx.Response) -> None:
        await resp.aread()
        self.seen.append(
            SeenResponse(
                resp.request.method,
                resp.request.url.path,
                resp.status_code,
                list(resp.headers.items()),
                resp.content,
            )
        )

    def client(self, ip: str = DEFAULT_IP) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=(ip, 40000)),
            base_url="http://t",
            event_hooks={"response": [self._record]},
        )

    # -- the two real login calls ---------------------------------------------------------------

    async def request_code(self, c: httpx.AsyncClient, phone: str) -> httpx.Response:
        return await c.post("/v1/auth/otp/request", json={"phone": phone})

    async def verify(
        self, c: httpx.AsyncClient, phone: str, code: str, *, consent: bool = True
    ) -> httpx.Response:
        body: dict[str, Any] = {"phone": phone, "code": code}
        if consent:
            body["consent"] = {"version": self.settings.consent_version, "accepted": True}
        return await c.post("/v1/auth/otp/verify", json=body, headers={"X-Client": "native"})

    async def login(self, c: httpx.AsyncClient, phone: str) -> Login:
        """request -> read the code from the in-memory sender -> verify; returns the token."""
        assert (await self.request_code(c, phone)).status_code == 202
        code = self.sender.last_code(phone)
        assert code is not None, "the in-memory sender saw no code (request was throttled?)"
        r = await self.verify(c, phone, code)
        assert r.status_code == 200, r.text
        body = r.json()
        return Login(body["user_id"], body["token"], phone)

    # -- direct database observations (owner role: evals only, never the app) ------------------

    def scalar(self, sql: str, **params: Any) -> Any:
        with self.owner_engine.connect() as conn:
            return conn.execute(text(sql), params).scalar_one()

    def dispose(self) -> None:
        self.auth_engine.dispose()
        self.owner_engine.dispose()
