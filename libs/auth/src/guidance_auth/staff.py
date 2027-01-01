"""Staff (library reviewer) login, lockout and session decisions. Pure.

Separate from the customer OTP login: its own token prefix, limits and much shorter sessions.
Order for a login: count the attempt, ``decide_staff_login``, then ``verify_staff_credentials``.
The caller answers every failure identically (unknown account, disabled, password, code, lock).
All datetimes must be timezone-aware.
"""

import functools
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from guidance_auth.codes import hash_token
from guidance_auth.limits import Decision
from guidance_auth.passwords import hash_password, verify_password
from guidance_auth.sessions import SessionTimes, session_valid, touch_times
from guidance_auth.totp import verify_totp

STAFF_TOKEN_PREFIX = "gst_"  # noqa: S105 (a public prefix, not a secret)
STAFF_IDLE_MINUTES = 30
STAFF_ABSOLUTE_HOURS = 8
STAFF_TOUCH_INTERVAL_SECONDS = 60


@dataclass(frozen=True)
class StaffLimits:
    max_account_failures: int = 5  # wrong password or wrong code
    account_window_seconds: int = 3600  # the caller counts failures over this window
    lock_seconds: int = 1800  # since the last failure
    max_ip_attempts: int = 20
    ip_window_seconds: int = 900  # the caller counts attempts over this window


@dataclass(frozen=True)
class StaffLoginCounts:
    account_failures_in_window: int
    last_failure_at: datetime | None
    ip_attempts_in_window: int


def decide_staff_login(counts: StaffLoginCounts, now: datetime, cfg: StaffLimits) -> Decision:
    if counts.account_failures_in_window >= cfg.max_account_failures:
        last = counts.last_failure_at
        # A missing timestamp or a clock that moved backward stays locked.
        if last is None or now - last < timedelta(seconds=cfg.lock_seconds):
            return Decision.LOCKED
    if counts.ip_attempts_in_window >= cfg.max_ip_attempts:
        return Decision.RATE_LIMITED
    return Decision.ALLOW


@functools.cache
def _dummy_hash() -> str:
    """Hash of a random password, so an unknown account costs as much as a real one."""
    return hash_password(secrets.token_urlsafe(32))


def verify_staff_credentials(
    password: str,
    stored_hash: str | None,
    code: str,
    totp_secret: bytes | None,
    now: datetime,
    last_used_step: int | None,
) -> int | None:
    """The TOTP step to store if both factors are right, else None.

    Pass None for ``stored_hash`` and ``totp_secret`` when the account is unknown or disabled.
    """
    password_ok = verify_password(password, stored_hash or _dummy_hash())
    step = None if totp_secret is None else verify_totp(totp_secret, code, now, last_used_step)
    if stored_hash is None or not password_ok:
        return None
    return step


def mint_staff_token() -> tuple[str, str]:
    """Return ``(token, token_hash)``; only the hash is stored."""
    token = STAFF_TOKEN_PREFIX + secrets.token_urlsafe(32)
    return token, hash_token(token)


def is_staff_token(token: str) -> bool:
    return isinstance(token, str) and token.startswith(STAFF_TOKEN_PREFIX)


def staff_session_times(now: datetime) -> SessionTimes:
    """Times for a session created by a successful password and code at ``now``."""
    absolute = now + timedelta(hours=STAFF_ABSOLUTE_HOURS)
    idle = now + timedelta(minutes=STAFF_IDLE_MINUTES)
    return SessionTimes(now, now, idle, absolute, None, now)


def staff_session_valid(
    s: SessionTimes,
    now: datetime,
    *,
    disabled: bool = False,
    credentials_changed_at: datetime | None = None,
) -> bool:
    if disabled or now < s.created_at:
        return False
    if credentials_changed_at is not None and credentials_changed_at >= s.created_at:
        return False
    return session_valid(s, now)


def staff_touch(s: SessionTimes, now: datetime) -> SessionTimes:
    """Slide the idle expiry. A session that already ended is returned unchanged."""
    if not session_valid(s, now):
        return s
    return touch_times(s, now, STAFF_IDLE_MINUTES / 60, STAFF_TOUCH_INTERVAL_SECONDS)
