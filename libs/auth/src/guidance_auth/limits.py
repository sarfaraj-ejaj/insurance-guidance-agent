"""Rate-limit and lockout decisions: counts in, ``Decision`` out. Pure.

All datetimes must be timezone-aware. A clock that moved backward fails closed (cooldown and
lock still apply). Every non-ALLOW decision means: send nothing / verify nothing; the API
layer answers identically either way.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum


class Decision(Enum):
    ALLOW = "allow"
    COOLDOWN = "cooldown"
    RATE_LIMITED = "rate_limited"
    LOCKED = "locked"


@dataclass(frozen=True)
class Limits:
    cooldown_seconds: int = 60
    request_per_number_hour: int = 5
    request_per_ip_hour: int = 20
    request_global_daily: int = 2000
    verify_per_ip_window: int = 10
    verify_ip_window_seconds: int = 900
    verify_fail_per_number_hour: int = 10
    number_lock_seconds: int = 1800
    max_attempts_per_challenge: int = 5
    otp_ttl_seconds: int = 300


@dataclass(frozen=True)
class RequestCounts:
    last_request_at: datetime | None  # latest challenge for this number
    number_last_hour: int
    ip_last_hour: int
    global_today: int


@dataclass(frozen=True)
class VerifyCounts:
    ip_attempts_in_window: int
    number_failures_last_hour: int
    last_failure_at: datetime | None  # latest failed verify for this number


def decide_request(counts: RequestCounts, now: datetime, cfg: Limits) -> Decision:
    if (
        counts.global_today >= cfg.request_global_daily
        or counts.number_last_hour >= cfg.request_per_number_hour
        or counts.ip_last_hour >= cfg.request_per_ip_hour
    ):
        return Decision.RATE_LIMITED
    last = counts.last_request_at
    if last is not None:
        elapsed = now - last
        if elapsed < timedelta(seconds=cfg.cooldown_seconds):  # includes negative (clock back)
            return Decision.COOLDOWN
    return Decision.ALLOW


def decide_verify(counts: VerifyCounts, now: datetime, cfg: Limits) -> Decision:
    if counts.number_failures_last_hour >= cfg.verify_fail_per_number_hour:
        last = counts.last_failure_at
        if last is None or now - last < timedelta(seconds=cfg.number_lock_seconds):
            return Decision.LOCKED
    if counts.ip_attempts_in_window >= cfg.verify_per_ip_window:
        return Decision.RATE_LIMITED
    return Decision.ALLOW
