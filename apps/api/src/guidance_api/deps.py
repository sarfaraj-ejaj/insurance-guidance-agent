"""Identity for the private app: the only place a user id is derived (Slice 4).

``current_user_id`` reads a session from ``Authorization: Bearer gs_...`` or from the session
cookie (never both: a bearer header wins and the cookie is then ignored), resolves it through the
auth store, checks expiry, touches ``last_seen`` at most every 5 minutes and returns the user id.
CSRF is checked only on the cookie path. Every credential failure is the same generic 401.

Private app only: the public app must never import this module (a test pins that).
Nothing here logs or returns a phone number, code, token or cookie value.
"""

import hashlib
import hmac
import ipaddress
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Protocol

from fastapi import Depends, Request
from guidance_auth import (
    Limits,
    OtpSender,
    SessionTimes,
    hash_token,
    session_valid,
    should_touch,
    touch_times,
)
from guidance_core import (
    AuthenticationError,
    GuidanceError,
    PermissionDeniedError,
    Settings,
    get_logger,
)
from guidance_db import (
    PgAuthStore,
    RequestCounts,
    SessionRow,
    VerifyCounts,
    VerifyOutcome,
    auth_engine,
)
from guidance_db import SessionTimes as DbSessionTimes
from guidance_db import UserRow as DbUserRow

log = get_logger("guidance_api")

SESSION_COOKIE = "__Host-guidance_session"  # noqa: S105 (a cookie name, not a secret)
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "guidance"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
DEV_ENVS = ("local", "test")
# Origins a browser front end may use against a local/test server. Staging and production take
# theirs from GUIDANCE_ALLOWED_ORIGINS (see ``private_app.parse_origins``).
LOCAL_ORIGINS = (
    "http://localhost",
    "http://localhost:3000",
    "http://localhost:5173",
    "http://localhost:8001",
    "http://127.0.0.1",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:8001",
)
_STUB_USER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_MAX_TOKEN_LENGTH = 128
GENERIC_UNAUTHENTICATED = "Authentication is required."


class AuthUnavailableError(GuidanceError):
    code = "service_unavailable"
    status = 503


class AuthStoreLike(Protocol):
    """What the API uses of ``PgAuthStore`` (tests inject an in-memory fake)."""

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
    ) -> str: ...

    async def verify_challenge(
        self, phone_hash: str, check: Callable[[bytes, str], bool], now: datetime
    ) -> VerifyOutcome: ...

    async def get_or_create_user(
        self, phone_hash: str, consent_version: str | None, *, now: datetime | None = None
    ) -> DbUserRow: ...

    async def begin_erasure(self, user_id: str, now: datetime) -> None: ...

    async def erase_user(self, user_id: str, *, now: datetime | None = None) -> None: ...

    async def create_session(
        self,
        user_id: str,
        token_hash: str,
        times: DbSessionTimes,
        ip_hash: str | None,
        *,
        user_agent_hash: str | None = None,
    ) -> str: ...

    async def resolve_session(self, token_hash: str, now: datetime) -> SessionRow | None: ...

    async def touch_session(
        self, session_id: str, now: datetime, idle_expires_at: datetime
    ) -> None: ...

    async def revoke_session(self, session_id: str, *, now: datetime | None = None) -> None: ...

    async def revoke_all(self, user_id: str, *, now: datetime | None = None) -> int: ...

    async def request_counts(
        self, phone_hash: str, ip_hash: str | None, now: datetime
    ) -> RequestCounts: ...

    async def verify_counts(
        self, phone_hash: str, ip_hash: str | None, now: datetime
    ) -> VerifyCounts: ...

    async def append_audit(
        self,
        event: str,
        user_id: str | None,
        ip_hash: str | None,
        outcome: str,
        *,
        at: datetime | None = None,
    ) -> None: ...


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class AuthRuntime:
    """Everything the auth routes and the identity dependency need. Built by the app factory;
    the store is created on first use so importing the app needs no database."""

    settings: Settings
    sender: OtpSender
    clock: Callable[[], datetime] = utc_now
    allowed_origins: tuple[str, ...] = ()
    store_factory: Callable[[], AuthStoreLike] | None = None
    _store: AuthStoreLike | None = field(default=None, repr=False)

    @property
    def store(self) -> AuthStoreLike:
        if self._store is None:
            try:
                if self.store_factory is not None:
                    self._store = self.store_factory()
                else:
                    self._store = PgAuthStore(auth_engine(self.settings.auth_database_url))
            except Exception as exc:
                log.error("auth_wiring_failure type=%s", type(exc).__name__)
                raise AuthUnavailableError(UNAVAILABLE) from None
        return self._store

    @property
    def pepper(self) -> bytes:
        return self.settings.auth_pepper.get_secret_value().encode()

    @property
    def phone_key(self) -> bytes:
        return self.settings.phone_key.get_secret_value().encode()

    @property
    def secure_cookie(self) -> bool:
        # Always: browsers drop a `__Host-` cookie without `Secure`, and Chromium and Firefox
        # accept a Secure cookie from http://localhost (treated as a secure context).
        return True

    @property
    def stub_identity_allowed(self) -> bool:
        return stub_identity_allowed(self.settings)

    @property
    def limits(self) -> Limits:
        s = self.settings
        return Limits(
            cooldown_seconds=s.otp_request_cooldown_seconds,
            request_per_number_hour=s.otp_requests_per_number_hour,
            request_per_ip_hour=s.otp_requests_per_ip_hour,
            request_global_daily=s.otp_daily_sms_budget,
            verify_per_ip_window=s.otp_verify_per_ip_15min,
            verify_ip_window_seconds=900,
            verify_fail_per_number_hour=s.otp_number_failures_per_hour,
            number_lock_seconds=s.otp_number_lockout_minutes * 60,
            max_attempts_per_challenge=s.otp_max_attempts,
            otp_ttl_seconds=s.otp_ttl_seconds,
        )

    def hash_ip(self, ip: str) -> str:
        """Keyed hash of the client address, truncated. Keyed with the OTP pepper (not the phone
        key) so losing the phone key never affects it; domain-separated by a prefix."""
        digest = hmac.new(self.pepper, b"ip|" + ip.encode("utf-8"), hashlib.sha256)
        return digest.hexdigest()[:32]


UNAVAILABLE = "The sign-in service is temporarily unavailable. Please try again later."


def stub_identity_allowed(settings: Settings) -> bool:
    """The ``X-Test-User-Id`` stub: only in local/test AND only when explicitly enabled."""
    return settings.env in DEV_ENVS and settings.allow_stub_identity


@contextmanager
def store_errors() -> Iterator[None]:
    """Turn any storage failure into a generic 503 (class name logged, never the message)."""
    try:
        yield
    except GuidanceError:
        raise
    except Exception as exc:
        log.error("auth_store_failure type=%s", type(exc).__name__)
        raise AuthUnavailableError(UNAVAILABLE) from None


def get_runtime(request: Request) -> AuthRuntime:
    runtime: AuthRuntime = request.app.state.auth
    return runtime


def client_ip(request: Request, trusted_proxy_hops: int) -> str:
    """Socket peer, unless ``trusted_proxy_hops`` > 0: then the Nth entry from the right of
    ``X-Forwarded-For`` (entries to the left are client controlled). Fewer entries than hops, or
    an entry that is not an IP address, falls back to the socket peer."""
    peer = request.client.host if request.client else "unknown"
    if trusted_proxy_hops > 0:
        raw = ",".join(request.headers.getlist("x-forwarded-for"))
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if len(parts) >= trusted_proxy_hops:
            try:
                return str(ipaddress.ip_address(parts[-trusted_proxy_hops]))
            except ValueError:
                pass
    return peer


@dataclass(frozen=True)
class Credential:
    token: str
    via_cookie: bool


def extract_credential(request: Request) -> Credential | None:
    """Bearer wins; the cookie is read only when no Authorization header is present at all.
    A malformed Authorization header yields a credential that never resolves (no fallback)."""
    header = request.headers.get("authorization")
    if header is not None:
        scheme, _, value = header.partition(" ")
        token = value.strip() if scheme.lower() == "bearer" else ""
        return Credential(token, via_cookie=False)
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie is not None:
        return Credential(cookie, via_cookie=True)
    return None


def check_csrf(request: Request, runtime: AuthRuntime) -> None:
    """Cookie path, state-changing methods: required custom header AND an allowed Origin
    (a missing Origin is refused: browsers always send it on such requests)."""
    if request.method in SAFE_METHODS:
        return
    ok = request.headers.get(CSRF_HEADER) == CSRF_VALUE
    origin = request.headers.get("origin")
    ok = ok and origin is not None and origin in runtime.allowed_origins
    if not ok:
        raise PermissionDeniedError("The request was refused.", code="csrf_failed")


def to_times(row: SessionRow) -> SessionTimes:
    return SessionTimes(
        created_at=row.created_at,
        last_seen_at=row.last_seen_at,
        idle_expires_at=row.idle_expires_at,
        absolute_expires_at=row.absolute_expires_at,
        revoked_at=row.revoked_at,
        verified_at=row.verified_at,
    )


async def resolve_credential(runtime: AuthRuntime, token: str) -> SessionRow | None:
    """Session for a token, or None. Touches ``last_seen`` at most every 5 minutes."""
    if not token.startswith("gs_") or len(token) > _MAX_TOKEN_LENGTH:
        return None
    now = runtime.clock()
    with store_errors():
        row = await runtime.store.resolve_session(hash_token(token), now)
    if row is None or not session_valid(to_times(row), now):
        return None
    times = to_times(row)
    if should_touch(times, now):
        slid = touch_times(times, now, runtime.settings.session_idle_hours)
        try:
            await runtime.store.touch_session(row.id, now, slid.idle_expires_at)
        except Exception as exc:  # a failed touch must not log the user out
            log.error("session_touch_failure type=%s", type(exc).__name__)
    return row


@dataclass(frozen=True)
class Caller:
    user_id: str
    session: SessionRow | None  # None for the development stub identity


async def current_caller(request: Request) -> Caller:
    runtime = get_runtime(request)
    credential = extract_credential(request)
    if credential is None:
        stub = request.headers.get("x-test-user-id")
        if runtime.stub_identity_allowed and stub and _STUB_USER_ID.fullmatch(stub):
            return Caller(stub, None)
        raise AuthenticationError(GENERIC_UNAUTHENTICATED)
    if credential.via_cookie:
        check_csrf(request, runtime)
    row = await resolve_credential(runtime, credential.token)
    if row is None:
        raise AuthenticationError(GENERIC_UNAUTHENTICATED)
    return Caller(row.user_id, row)


async def current_user_id(caller: Annotated[Caller, Depends(current_caller)]) -> str:
    return caller.user_id


UserId = Annotated[str, Depends(current_user_id)]
CurrentCaller = Annotated[Caller, Depends(current_caller)]
