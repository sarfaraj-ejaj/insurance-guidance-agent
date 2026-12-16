from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from guidance_auth import (
    Decision,
    Limits,
    RequestCounts,
    SessionTimes,
    VerifyCounts,
    consent_ok,
    decide_request,
    decide_verify,
    reauth_fresh,
    session_times,
    session_valid,
    should_touch,
    touch_times,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
CFG = Limits()


def rc(last: datetime | None = None, n: int = 0, ip: int = 0, g: int = 0) -> RequestCounts:
    return RequestCounts(last, n, ip, g)


def test_request_allow_when_empty() -> None:
    assert decide_request(rc(), NOW, CFG) is Decision.ALLOW


@pytest.mark.parametrize(
    ("age", "want"),
    [
        (0, Decision.COOLDOWN),
        (59, Decision.COOLDOWN),
        (60, Decision.ALLOW),
        (61, Decision.ALLOW),
        (-5, Decision.COOLDOWN),
    ],  # clock moved backward: fail closed
)
def test_cooldown_edge(age: int, want: Decision) -> None:
    assert decide_request(rc(NOW - timedelta(seconds=age)), NOW, CFG) is want


@pytest.mark.parametrize(
    ("kw", "want"),
    [
        ({"n": 4}, Decision.ALLOW),
        ({"n": 5}, Decision.RATE_LIMITED),
        ({"ip": 19}, Decision.ALLOW),
        ({"ip": 20}, Decision.RATE_LIMITED),
        ({"g": 1999}, Decision.ALLOW),
        ({"g": 2000}, Decision.RATE_LIMITED),
    ],
)
def test_request_exact_limits(kw: dict[str, int], want: Decision) -> None:
    c = RequestCounts(None, kw.get("n", 0), kw.get("ip", 0), kw.get("g", 0))
    assert decide_request(c, NOW, CFG) is want


def test_rate_limit_beats_cooldown() -> None:
    assert decide_request(rc(NOW, n=5), NOW, CFG) is Decision.RATE_LIMITED


def test_custom_limits() -> None:
    cfg = replace(CFG, cooldown_seconds=10, request_per_number_hour=1)
    assert decide_request(rc(n=1), NOW, cfg) is Decision.RATE_LIMITED


def test_verify_defaults_allow() -> None:
    assert decide_verify(VerifyCounts(0, 0, None), NOW, CFG) is Decision.ALLOW


@pytest.mark.parametrize(("ip", "want"), [(9, Decision.ALLOW), (10, Decision.RATE_LIMITED)])
def test_verify_ip_limit(ip: int, want: Decision) -> None:
    assert decide_verify(VerifyCounts(ip, 0, None), NOW, CFG) is want


@pytest.mark.parametrize(
    ("fails", "age", "want"),
    [
        (9, 0, Decision.ALLOW),
        (10, 0, Decision.LOCKED),
        (10, 1799, Decision.LOCKED),
        (10, 1800, Decision.ALLOW),
        (10, -10, Decision.LOCKED),
        (50, 100, Decision.LOCKED),
    ],
)
def test_number_lock_and_expiry(fails: int, age: int, want: Decision) -> None:
    c = VerifyCounts(0, fails, NOW - timedelta(seconds=age))
    assert decide_verify(c, NOW, CFG) is want


def test_lock_without_timestamp_fails_closed() -> None:
    assert decide_verify(VerifyCounts(0, 10, None), NOW, CFG) is Decision.LOCKED


def test_lock_beats_ip_limit() -> None:
    assert decide_verify(VerifyCounts(99, 10, NOW), NOW, CFG) is Decision.LOCKED


def test_limits_defaults() -> None:
    assert (CFG.cooldown_seconds, CFG.request_per_number_hour, CFG.request_per_ip_hour) == (
        60,
        5,
        20,
    )
    assert (
        CFG.request_global_daily,
        CFG.verify_per_ip_window,
        CFG.verify_fail_per_number_hour,
    ) == (2000, 10, 10)
    assert (CFG.number_lock_seconds, CFG.max_attempts_per_challenge, CFG.otp_ttl_seconds) == (
        1800,
        5,
        300,
    )


def test_session_times_and_validity_boundaries() -> None:
    s = session_times(NOW, 24, 7)
    assert s.verified_at == NOW and s.revoked_at is None
    assert s.idle_expires_at == NOW + timedelta(hours=24)
    assert s.absolute_expires_at == NOW + timedelta(days=7)
    assert session_valid(s, NOW)
    assert session_valid(s, s.idle_expires_at - timedelta(microseconds=1))
    assert not session_valid(s, s.idle_expires_at)
    assert not session_valid(replace(s, revoked_at=NOW), NOW)


def test_absolute_expiry_wins() -> None:
    s = SessionTimes(NOW, NOW, NOW + timedelta(days=30), NOW + timedelta(days=1))
    assert session_valid(s, NOW + timedelta(hours=23))
    assert not session_valid(s, NOW + timedelta(days=1))


def test_idle_capped_by_absolute() -> None:
    assert session_times(NOW, 48, 1).idle_expires_at == NOW + timedelta(days=1)


def test_touch_throttled_and_capped() -> None:
    s = session_times(NOW, 24, 7)
    assert not should_touch(s, NOW + timedelta(seconds=299))
    assert touch_times(s, NOW + timedelta(seconds=299), 24) is s
    later = NOW + timedelta(seconds=300)
    t = touch_times(s, later, 24)
    assert t.last_seen_at == later and t.idle_expires_at == later + timedelta(hours=24)
    near_end = NOW + timedelta(days=6, hours=23)
    t2 = touch_times(s, near_end, 24)
    assert t2.idle_expires_at == s.absolute_expires_at
    assert t2.verified_at == s.verified_at and t2.created_at == s.created_at


@pytest.mark.parametrize(
    ("age", "want"), [(0, True), (299, True), (300, True), (301, False), (-1, False)]
)
def test_reauth_window(age: int, want: bool) -> None:
    assert reauth_fresh(NOW - timedelta(seconds=age), NOW) is want


def test_reauth_none_and_custom_window() -> None:
    assert not reauth_fresh(None, NOW)
    assert reauth_fresh(NOW - timedelta(seconds=30), NOW, window_seconds=30)
    assert not reauth_fresh(NOW - timedelta(seconds=31), NOW, window_seconds=30)


@pytest.mark.parametrize(
    ("have", "cur", "want"),
    [
        ("v1", "v1", True),
        ("v1", "v2", False),
        (None, "v1", False),
        ("", "", False),
        ("v1", "", False),
    ],
)
def test_consent_ok(have: str | None, cur: str, want: bool) -> None:
    assert consent_ok(have, cur) is want
