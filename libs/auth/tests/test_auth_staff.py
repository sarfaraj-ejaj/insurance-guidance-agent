from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from guidance_auth import (
    Decision,
    ScryptParams,
    StaffLimits,
    StaffLoginCounts,
    decide_staff_login,
    hash_password,
    hash_token,
    is_staff_token,
    mint_staff_token,
    mint_token,
    staff_session_times,
    staff_session_valid,
    staff_touch,
    totp_code,
    verify_staff_credentials,
)
from guidance_auth import staff as module

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
CFG = StaffLimits()
SECRET = b"12345678901234567890"
PASSWORD = "fictional-test-passphrase"
STORED = hash_password(PASSWORD, ScryptParams(n=2**14, p=1))


def minutes(n: float) -> timedelta:
    return timedelta(minutes=n)


def test_session_defaults() -> None:
    s = staff_session_times(NOW)
    assert s.idle_expires_at == NOW + minutes(30)
    assert s.absolute_expires_at == NOW + timedelta(hours=8)
    assert staff_session_valid(s, NOW)
    assert staff_session_valid(s, NOW + minutes(29.9))
    assert not staff_session_valid(s, NOW + minutes(30))


def test_session_slides_but_never_past_absolute() -> None:
    s = staff_session_times(NOW)
    assert staff_touch(s, NOW + timedelta(seconds=59)) is s
    now = NOW
    while now < NOW + timedelta(hours=8) - minutes(20):
        now += minutes(20)
        assert staff_session_valid(s, now)
        s = staff_touch(s, now)
    assert s.idle_expires_at == s.absolute_expires_at
    assert not staff_session_valid(s, NOW + timedelta(hours=8))


def test_touch_does_not_revive_an_ended_session() -> None:
    s = staff_session_times(NOW)
    assert staff_touch(s, NOW + minutes(31)) is s
    revoked = replace(s, revoked_at=NOW)
    assert staff_touch(revoked, NOW + minutes(5)) is revoked


def test_session_ends_on_disable_or_credential_change() -> None:
    s = staff_session_times(NOW)
    assert not staff_session_valid(s, NOW, disabled=True)
    assert not staff_session_valid(s, NOW, credentials_changed_at=NOW)
    assert not staff_session_valid(s, NOW, credentials_changed_at=NOW + minutes(1))
    assert staff_session_valid(s, NOW, credentials_changed_at=NOW - minutes(1))


def test_session_from_the_future_is_invalid() -> None:
    assert not staff_session_valid(staff_session_times(NOW), NOW - timedelta(seconds=1))


def test_staff_token_is_distinct() -> None:
    token, digest = mint_staff_token()
    assert token.startswith("gst_") and len(token) > 40
    assert digest == hash_token(token)
    assert is_staff_token(token)
    assert not is_staff_token(mint_token()[0])
    assert not is_staff_token(None)  # type: ignore[arg-type]


def counts(account: int = 0, ip: int = 0, age: float | None = 0) -> StaffLoginCounts:
    last = None if age is None else NOW - timedelta(seconds=age)
    return StaffLoginCounts(account, last, ip)


def test_limit_defaults() -> None:
    assert (CFG.max_account_failures, CFG.account_window_seconds, CFG.lock_seconds) == (
        5,
        3600,
        1800,
    )
    assert (CFG.max_ip_attempts, CFG.ip_window_seconds) == (20, 900)


@pytest.mark.parametrize(
    ("c", "want"),
    [
        (counts(), Decision.ALLOW),
        (counts(4), Decision.ALLOW),
        (counts(5), Decision.LOCKED),
        (counts(5, age=1799), Decision.LOCKED),
        (counts(5, age=1800), Decision.ALLOW),
        (counts(5, age=-10), Decision.LOCKED),
        (counts(5, age=None), Decision.LOCKED),
        (counts(ip=19), Decision.ALLOW),
        (counts(ip=20), Decision.RATE_LIMITED),
        (counts(5, ip=99), Decision.LOCKED),
    ],
)
def test_lockout(c: StaffLoginCounts, want: Decision) -> None:
    assert decide_staff_login(c, NOW, CFG) is want


def test_credentials_need_both_factors() -> None:
    step = int(NOW.timestamp()) // 30
    code = totp_code(SECRET, NOW)
    assert verify_staff_credentials(PASSWORD, STORED, code, SECRET, NOW, None) == step
    assert verify_staff_credentials("wrong-passphrase", STORED, code, SECRET, NOW, None) is None
    assert verify_staff_credentials(PASSWORD, STORED, "000000", SECRET, NOW, None) is None
    assert verify_staff_credentials(PASSWORD, STORED, code, SECRET, NOW, step) is None
    assert verify_staff_credentials(PASSWORD, STORED, code, None, NOW, None) is None
    assert verify_staff_credentials(PASSWORD, None, code, SECRET, NOW, None) is None


@pytest.mark.parametrize("stored", [STORED, None])
def test_scrypt_always_runs(stored: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unknown account and wrong code must cost the same as a wrong password."""
    seen: list[str] = []

    def spy(password: str, value: str) -> bool:
        seen.append(value)
        return False

    monkeypatch.setattr(module, "verify_password", spy)
    assert verify_staff_credentials(PASSWORD, stored, "bad", SECRET, NOW, None) is None
    assert len(seen) == 1
    assert seen[0].startswith("scrypt$")
    if stored is None:
        assert seen[0].startswith("scrypt$65536$8$2$")
