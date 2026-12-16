"""Session expiry, touch and re-authentication freshness. Pure; datetimes are timezone-aware."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

TOUCH_INTERVAL_SECONDS = 300
REAUTH_WINDOW_SECONDS = 300


@dataclass(frozen=True)
class SessionTimes:
    created_at: datetime
    last_seen_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime
    revoked_at: datetime | None = None
    verified_at: datetime | None = None  # last OTP proof; gates erasure


def session_times(now: datetime, idle_hours: float, absolute_days: float) -> SessionTimes:
    """Times for a session created by a successful OTP verify at ``now``."""
    absolute = now + timedelta(days=absolute_days)
    idle = min(now + timedelta(hours=idle_hours), absolute)
    return SessionTimes(now, now, idle, absolute, None, now)


def session_valid(s: SessionTimes, now: datetime) -> bool:
    if s.revoked_at is not None:
        return False
    return now < s.idle_expires_at and now < s.absolute_expires_at


def should_touch(
    s: SessionTimes, now: datetime, interval_seconds: int = TOUCH_INTERVAL_SECONDS
) -> bool:
    return now - s.last_seen_at >= timedelta(seconds=interval_seconds)


def touch_times(
    s: SessionTimes,
    now: datetime,
    idle_hours: float,
    interval_seconds: int = TOUCH_INTERVAL_SECONDS,
) -> SessionTimes:
    """Slide the idle expiry (capped by the absolute one), at most once per interval."""
    if not should_touch(s, now, interval_seconds):
        return s
    idle = min(now + timedelta(hours=idle_hours), s.absolute_expires_at)
    return replace(s, last_seen_at=now, idle_expires_at=idle)


def reauth_fresh(
    verified_at: datetime | None, now: datetime, window_seconds: int = REAUTH_WINDOW_SECONDS
) -> bool:
    """True if an OTP was verified within the window (inclusive). Future timestamps are stale."""
    if verified_at is None:
        return False
    elapsed = now - verified_at
    return timedelta(0) <= elapsed <= timedelta(seconds=window_seconds)


def consent_ok(consent_version: str | None, current_version: str) -> bool:
    return bool(consent_version) and bool(current_version) and consent_version == current_version
