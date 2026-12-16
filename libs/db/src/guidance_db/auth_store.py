"""Identity store: users, one-time-code challenges, sessions, audit (migration 0004).

Use an engine that connects as ``guidance_auth`` (``auth_engine()``); no other role can reach
these tables. Methods take plain values and return plain dataclasses. This module never imports
``guidance_auth``: code comparison is a callback. Hashes, salts and tokens are never returned
to callers beyond what the signature says, never logged and never put in error text.

Engines are synchronous; async methods use ``asyncio.to_thread`` like the other stores.
"""

import asyncio
import enum
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from guidance_core.ids import new_id
from sqlalchemy import Engine, text

from guidance_db.session import make_engine, session_scope
from guidance_db.urls import get_auth_database_url

AUDIT_EVENTS = (
    "otp_requested",
    "otp_verified",
    "otp_failed",
    "otp_locked",
    "session_revoked",
    "account_deleted",
    "rate_limited",
)
CHALLENGE_GRACE = timedelta(days=1)  # keep spent challenges this long: lockout counters read them


def auth_engine(url: str | None = None) -> Engine:
    """Engine for the ``guidance_auth`` role (the only role that can read identity tables)."""
    return make_engine(url or get_auth_database_url())


class VerifyOutcome(enum.StrEnum):
    OK = "ok"
    BAD = "bad"
    EXPIRED = "expired"
    LOCKED = "locked"


@dataclass(frozen=True)
class UserRow:
    id: str
    created: bool  # True when this call created the user
    consent_version: str | None
    consent_at: datetime | None
    deleted_at: datetime | None


@dataclass(frozen=True)
class SessionTimes:
    created_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime
    verified_at: datetime | None = None


@dataclass(frozen=True)
class SessionRow:
    id: str
    user_id: str
    created_at: datetime
    verified_at: datetime | None
    last_seen_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime
    revoked_at: datetime | None


@dataclass(frozen=True)
class RequestCounts:
    last_request_at: datetime | None  # newest challenge for this number (cooldown)
    number_last_hour: int
    ip_last_hour: int
    global_last_day: int  # rolling 24 h, all numbers (daily SMS budget)


@dataclass(frozen=True)
class VerifyCounts:
    number_failed_last_hour: int  # wrong codes for this number in the last hour
    number_last_failure_at: datetime | None
    ip_attempts_last_15_min: int  # verified + failed audit events from this ip


@dataclass(frozen=True)
class PurgeResult:
    challenges: int
    sessions: int


def _session_row(m: Any) -> SessionRow:
    return SessionRow(**dict(m))


class PgAuthStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    # -- challenges ---------------------------------------------------------------------------

    def _create_challenge(
        self,
        phone_hash: str,
        salt: bytes,
        code_hash: str,
        expires_at: datetime,
        ip_hash: str | None,
        max_attempts: int,
        now: datetime | None,
    ) -> str:
        cid = new_id("otp")
        with session_scope(None, engine=self._engine) as s:
            s.execute(
                text(
                    "INSERT INTO otp_challenge (id, phone_hash, salt, code_hash, created_at, "
                    "expires_at, max_attempts, request_ip_hash) VALUES (:id, :ph, :salt, :ch, "
                    "coalesce(:now, now()), :exp, :max, :ip)"
                ),
                {
                    "id": cid, "ph": phone_hash, "salt": salt, "ch": code_hash,
                    "now": now, "exp": expires_at, "max": max_attempts, "ip": ip_hash,
                },
            )  # fmt: skip
        return cid

    def _verify_challenge(
        self, phone_hash: str, check: Callable[[bytes, str], bool], now: datetime
    ) -> VerifyOutcome:
        with session_scope(None, engine=self._engine) as s:
            row = (
                s.execute(
                    text(
                        "SELECT id, salt, code_hash, attempts, max_attempts, expires_at, "
                        "locked_at FROM otp_challenge "
                        "WHERE phone_hash = :ph AND consumed_at IS NULL "
                        "ORDER BY created_at DESC, id DESC LIMIT 1 FOR UPDATE"
                    ),
                    {"ph": phone_hash},
                )
                .mappings()
                .first()
            )
            if row is None:
                return VerifyOutcome.BAD
            if row["locked_at"] is not None or row["attempts"] >= row["max_attempts"]:
                return VerifyOutcome.LOCKED
            if row["expires_at"] <= now:
                return VerifyOutcome.EXPIRED
            if check(bytes(row["salt"]), row["code_hash"]):
                s.execute(
                    text("UPDATE otp_challenge SET consumed_at = :now WHERE id = :id"),
                    {"now": now, "id": row["id"]},
                )
                return VerifyOutcome.OK
            attempts = row["attempts"] + 1
            s.execute(
                text(
                    "UPDATE otp_challenge SET attempts = :a, last_attempt_at = :now, "
                    "locked_at = CASE WHEN :a >= max_attempts THEN :now ELSE locked_at END "
                    "WHERE id = :id"
                ),
                {"a": attempts, "now": now, "id": row["id"]},
            )
            return VerifyOutcome.BAD

    # -- users --------------------------------------------------------------------------------

    def _get_or_create_user(
        self, phone_hash: str, consent_version: str | None, now: datetime | None
    ) -> UserRow:
        with session_scope(None, engine=self._engine) as s:
            inserted = s.execute(
                text(
                    "INSERT INTO app_user (id, phone_hash, consent_version, consent_at) "
                    "VALUES (:id, :ph, :cv, CASE WHEN CAST(:cv AS text) IS NULL THEN NULL "
                    "ELSE coalesce(:now, now()) END) "
                    "ON CONFLICT (phone_hash) DO NOTHING RETURNING id"
                ),
                {"id": new_id("usr"), "ph": phone_hash, "cv": consent_version, "now": now},
            ).first()
            row = (
                s.execute(
                    text(
                        "SELECT id, consent_version, consent_at, deleted_at FROM app_user "
                        "WHERE phone_hash = :ph"
                    ),
                    {"ph": phone_hash},
                )
                .mappings()
                .one()
            )
        return UserRow(
            id=row["id"],
            created=inserted is not None,
            consent_version=row["consent_version"],
            consent_at=row["consent_at"],
            deleted_at=row["deleted_at"],
        )

    def _begin_erasure(self, user_id: str, now: datetime) -> None:
        with session_scope(None, engine=self._engine) as s:
            s.execute(
                text("UPDATE app_user SET deleted_at = coalesce(deleted_at, :now) WHERE id = :u"),
                {"now": now, "u": user_id},
            )
            s.execute(
                text("UPDATE auth_session SET revoked_at = :now WHERE user_id = :u "
                     "AND revoked_at IS NULL"),
                {"now": now, "u": user_id},
            )  # fmt: skip

    def _erase_user(self, user_id: str, now: datetime | None) -> None:
        with session_scope(None, engine=self._engine) as s:
            phone = s.execute(
                text("SELECT phone_hash FROM app_user WHERE id = :u"), {"u": user_id}
            ).scalar()
            s.execute(text("DELETE FROM auth_session WHERE user_id = :u"), {"u": user_id})
            if phone is not None:
                s.execute(text("DELETE FROM otp_challenge WHERE phone_hash = :p"), {"p": phone})
            s.execute(text("DELETE FROM app_user WHERE id = :u"), {"u": user_id})
            s.execute(
                text(
                    "INSERT INTO auth_audit_event (id, at, event, user_id, outcome) "
                    "VALUES (:id, coalesce(:now, now()), 'account_deleted', :u, 'ok')"
                ),
                {"id": new_id("aud"), "now": now, "u": user_id},
            )

    # -- sessions -----------------------------------------------------------------------------

    def _create_session(
        self,
        user_id: str,
        token_hash: str,
        times: SessionTimes,
        ip_hash: str | None,
        user_agent_hash: str | None,
    ) -> str:
        sid = new_id("ses")
        with session_scope(None, engine=self._engine) as s:
            s.execute(
                text(
                    "INSERT INTO auth_session (id, user_id, token_hash, created_at, verified_at, "
                    "last_seen_at, idle_expires_at, absolute_expires_at, ip_hash, "
                    "user_agent_hash) VALUES (:id, :u, :th, :c, :v, :c, :idle, :abs, :ip, :ua)"
                ),
                {
                    "id": sid, "u": user_id, "th": token_hash, "c": times.created_at,
                    "v": times.verified_at, "idle": times.idle_expires_at,
                    "abs": times.absolute_expires_at, "ip": ip_hash, "ua": user_agent_hash,
                },
            )  # fmt: skip
        return sid

    def _resolve_session(self, token_hash: str, now: datetime) -> SessionRow | None:
        with session_scope(None, engine=self._engine) as s:
            row = (
                s.execute(
                    text(
                        "SELECT s.id, s.user_id, s.created_at, s.verified_at, s.last_seen_at, "
                        "s.idle_expires_at, s.absolute_expires_at, s.revoked_at"
                        " FROM auth_session s JOIN app_user u ON u.id = s.user_id "
                        "WHERE s.token_hash = :th AND s.revoked_at IS NULL "
                        "AND s.idle_expires_at > :now AND s.absolute_expires_at > :now "
                        "AND u.deleted_at IS NULL"
                    ),
                    {"th": token_hash, "now": now},
                )
                .mappings()
                .first()
            )
        return None if row is None else _session_row(row)

    def _touch_session(self, session_id: str, now: datetime, idle_expires_at: datetime) -> None:
        with session_scope(None, engine=self._engine) as s:
            s.execute(
                text(
                    "UPDATE auth_session SET last_seen_at = :now, "
                    "idle_expires_at = least(:idle, absolute_expires_at) "
                    "WHERE id = :id AND revoked_at IS NULL"
                ),
                {"now": now, "idle": idle_expires_at, "id": session_id},
            )

    def _mark_verified(self, session_id: str, now: datetime) -> None:
        with session_scope(None, engine=self._engine) as s:
            s.execute(
                text("UPDATE auth_session SET verified_at = :now WHERE id = :id "
                     "AND revoked_at IS NULL"),
                {"now": now, "id": session_id},
            )  # fmt: skip

    def _revoke_session(self, session_id: str, now: datetime | None) -> None:
        with session_scope(None, engine=self._engine) as s:
            s.execute(
                text(
                    "UPDATE auth_session SET revoked_at = coalesce(:now, now()) "
                    "WHERE id = :id AND revoked_at IS NULL"
                ),
                {"now": now, "id": session_id},
            )

    def _revoke_all(self, user_id: str, now: datetime | None) -> int:
        with session_scope(None, engine=self._engine) as s:
            res = s.execute(
                text(
                    "UPDATE auth_session SET revoked_at = coalesce(:now, now()) "
                    "WHERE user_id = :u AND revoked_at IS NULL RETURNING id"
                ),
                {"now": now, "u": user_id},
            )
            return len(res.all())

    # -- counters, audit, purge ---------------------------------------------------------------

    def _request_counts(self, phone_hash: str, ip_hash: str | None, now: datetime) -> RequestCounts:
        with session_scope(None, engine=self._engine) as s:
            r = (
                s.execute(
                    text(
                        "SELECT "
                        "max(created_at) FILTER (WHERE phone_hash = :ph) AS last_at, "
                        "count(*) FILTER (WHERE phone_hash = :ph AND created_at > :h) AS num, "
                        "count(*) FILTER (WHERE CAST(:ip AS text) IS NOT NULL "
                        "AND request_ip_hash = :ip AND created_at > :h) AS ipn, "
                        "count(*) AS glob "
                        "FROM otp_challenge WHERE created_at > :d AND created_at <= :now"
                    ),
                    {
                        "ph": phone_hash,
                        "ip": ip_hash,
                        "now": now,
                        "h": now - timedelta(hours=1),
                        "d": now - timedelta(days=1),
                    },
                )  # fmt: skip
                .mappings()
                .one()
            )
        return RequestCounts(
            last_request_at=r["last_at"],
            number_last_hour=int(r["num"]),
            ip_last_hour=int(r["ipn"]),
            global_last_day=int(r["glob"]),
        )

    def _verify_counts(self, phone_hash: str, ip_hash: str | None, now: datetime) -> VerifyCounts:
        with session_scope(None, engine=self._engine) as s:
            num = (
                s.execute(
                    text(
                        "SELECT coalesce(sum(attempts), 0) AS failed, max(last_attempt_at) AS last "
                        "FROM otp_challenge WHERE phone_hash = :ph AND last_attempt_at > :h "
                        "AND last_attempt_at <= :now"
                    ),
                    {"ph": phone_hash, "h": now - timedelta(hours=1), "now": now},
                )
                .mappings()
                .one()
            )
            ip_n = 0
            if ip_hash is not None:
                ip_n = int(
                    s.execute(
                        text(
                            "SELECT count(*) FROM auth_audit_event WHERE ip_hash = :ip "
                            "AND event IN ('otp_verified', 'otp_failed') "
                            "AND at > :w AND at <= :now"
                        ),
                        {"ip": ip_hash, "w": now - timedelta(minutes=15), "now": now},
                    ).scalar_one()
                )
        return VerifyCounts(
            number_failed_last_hour=int(num["failed"]),
            number_last_failure_at=num["last"],
            ip_attempts_last_15_min=ip_n,
        )

    def _append_audit(
        self,
        event: str,
        user_id: str | None,
        ip_hash: str | None,
        outcome: str,
        at: datetime | None,
    ) -> None:
        if event not in AUDIT_EVENTS:
            raise ValueError(f"unknown audit event {event!r}")
        with session_scope(None, engine=self._engine) as s:
            s.execute(
                text(
                    "INSERT INTO auth_audit_event (id, at, event, user_id, ip_hash, outcome) "
                    "VALUES (:id, coalesce(:at, now()), :e, :u, :ip, :o)"
                ),
                {"id": new_id("aud"), "at": at, "e": event, "u": user_id, "ip": ip_hash,
                 "o": outcome},
            )  # fmt: skip

    def _purge_expired(self, now: datetime) -> PurgeResult:
        with session_scope(None, engine=self._engine) as s:
            c = s.execute(
                text("DELETE FROM otp_challenge WHERE expires_at < :t RETURNING id"),
                {"t": now - CHALLENGE_GRACE},
            )
            n_c = len(c.all())
            ss = s.execute(
                text(
                    "DELETE FROM auth_session WHERE revoked_at IS NOT NULL "
                    "OR idle_expires_at < :now OR absolute_expires_at < :now RETURNING id"
                ),
                {"now": now},
            )
            n_s = len(ss.all())
        return PurgeResult(challenges=n_c, sessions=n_s)

    # -- async API ----------------------------------------------------------------------------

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
        return await asyncio.to_thread(
            self._create_challenge,
            phone_hash, salt, code_hash, expires_at, ip_hash, max_attempts, now,
        )  # fmt: skip

    async def verify_challenge(
        self, phone_hash: str, check: Callable[[bytes, str], bool], now: datetime
    ) -> VerifyOutcome:
        """Lock the newest unconsumed challenge, compare, count a miss, consume on success."""
        return await asyncio.to_thread(self._verify_challenge, phone_hash, check, now)

    async def get_or_create_user(
        self, phone_hash: str, consent_version: str | None, *, now: datetime | None = None
    ) -> UserRow:
        return await asyncio.to_thread(self._get_or_create_user, phone_hash, consent_version, now)

    async def begin_erasure(self, user_id: str, now: datetime) -> None:
        """Erasure step 1: mark the user deleted and revoke every session."""
        await asyncio.to_thread(self._begin_erasure, user_id, now)

    async def erase_user(self, user_id: str, *, now: datetime | None = None) -> None:
        await asyncio.to_thread(self._erase_user, user_id, now)

    async def create_session(
        self,
        user_id: str,
        token_hash: str,
        times: SessionTimes,
        ip_hash: str | None,
        *,
        user_agent_hash: str | None = None,
    ) -> str:
        return await asyncio.to_thread(
            self._create_session, user_id, token_hash, times, ip_hash, user_agent_hash
        )

    async def resolve_session(self, token_hash: str, now: datetime) -> SessionRow | None:
        return await asyncio.to_thread(self._resolve_session, token_hash, now)

    async def touch_session(
        self, session_id: str, now: datetime, idle_expires_at: datetime
    ) -> None:
        await asyncio.to_thread(self._touch_session, session_id, now, idle_expires_at)

    async def mark_session_verified(self, session_id: str, now: datetime) -> None:
        await asyncio.to_thread(self._mark_verified, session_id, now)

    async def revoke_session(self, session_id: str, *, now: datetime | None = None) -> None:
        await asyncio.to_thread(self._revoke_session, session_id, now)

    async def revoke_all(self, user_id: str, *, now: datetime | None = None) -> int:
        return await asyncio.to_thread(self._revoke_all, user_id, now)

    async def request_counts(
        self, phone_hash: str, ip_hash: str | None, now: datetime
    ) -> RequestCounts:
        return await asyncio.to_thread(self._request_counts, phone_hash, ip_hash, now)

    async def verify_counts(
        self, phone_hash: str, ip_hash: str | None, now: datetime
    ) -> VerifyCounts:
        return await asyncio.to_thread(self._verify_counts, phone_hash, ip_hash, now)

    async def append_audit(
        self,
        event: str,
        user_id: str | None,
        ip_hash: str | None,
        outcome: str,
        *,
        at: datetime | None = None,
    ) -> None:
        await asyncio.to_thread(self._append_audit, event, user_id, ip_hash, outcome, at)

    async def purge_expired(self, now: datetime) -> PurgeResult:
        return await asyncio.to_thread(self._purge_expired, now)
