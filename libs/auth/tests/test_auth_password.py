from dataclasses import replace

import pytest
from guidance_auth import (
    PASSWORD_MAX_LENGTH,
    PASSWORD_MIN_LENGTH,
    ScryptParams,
    hash_password,
    password_needs_rehash,
    password_problem,
    verify_password,
)

# Cheapest parameters verify accepts, to keep the tests fast.
FAST = ScryptParams(n=2**14, r=8, p=1)
PASSWORD = "fictional-test-passphrase"  # invented test value


def test_defaults() -> None:
    assert ScryptParams() == ScryptParams(n=2**16, r=8, p=2)
    assert (PASSWORD_MIN_LENGTH, PASSWORD_MAX_LENGTH) == (12, 128)


def test_default_hash_round_trip() -> None:
    stored = hash_password(PASSWORD)
    assert stored.startswith("scrypt$65536$8$2$")
    assert PASSWORD not in stored
    assert verify_password(PASSWORD, stored)
    assert not password_needs_rehash(stored)


def test_wrong_password_and_fresh_salt() -> None:
    a, b = hash_password(PASSWORD, FAST), hash_password(PASSWORD, FAST)
    assert a != b
    assert verify_password(PASSWORD, a)
    assert not verify_password(PASSWORD + "x", a)
    assert not verify_password("", a)


def test_compare_is_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = hash_password(PASSWORD, FAST)
    calls: list[tuple[bytes, bytes]] = []

    def spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return False

    monkeypatch.setattr("hmac.compare_digest", spy)
    assert not verify_password(PASSWORD, stored)
    assert len(calls) == 1


def test_unicode_forms_match() -> None:
    composed, decomposed = "caf\u00e9-passphrase-x", "cafe\u0301-passphrase-x"
    assert verify_password(decomposed, hash_password(composed, FAST))


@pytest.mark.parametrize(
    ("password", "want"),
    [
        ("a1b2c3d4e5f", "too_short"),
        ("abcdefghijkl", None),
        ("abcde" * 25 + "abc", None),
        ("abcde" * 25 + "abcd", "too_long"),
        ("a" * 20, "too_repetitive"),
        ("            ", "too_repetitive"),
        ("Reviewer.One-2026", "contains_username"),
        ("abcdefghijk\ud800", "invalid"),
    ],
)
def test_password_problem(password: str, want: str | None) -> None:
    assert password_problem(password, username="reviewer.one") == want


def test_hash_refuses_bad_password_without_echoing_it() -> None:
    with pytest.raises(ValueError, match="too_short") as error:
        hash_password("secretish", FAST)
    assert "secretish" not in str(error.value)


@pytest.mark.parametrize(
    "params",
    [
        ScryptParams(n=2**13),
        ScryptParams(n=2**16 + 1),
        ScryptParams(n=2**21),
        ScryptParams(r=7),
        ScryptParams(r=64),
        ScryptParams(p=0),
        ScryptParams(p=64),
        ScryptParams(n=2**20, r=16),  # more memory than the cap
    ],
)
def test_out_of_bounds_parameters(params: ScryptParams) -> None:
    with pytest.raises(ValueError, match="parameters"):
        hash_password(PASSWORD, params)
    good = hash_password(PASSWORD, FAST).split("$")
    good[1:4] = [str(params.n), str(params.r), str(params.p)]
    assert not verify_password(PASSWORD, "$".join(good))


def test_malformed_stored_value_is_false_not_error() -> None:
    good = hash_password(PASSWORD, FAST)
    salt, digest = good.split("$")[4:]
    bad = [
        "",
        "scrypt",
        "plain$" + good,
        good.replace("scrypt", "md5"),
        good + "$x",
        good[:-4],
        f"scrypt$16384$8$1$$ {digest}",
        f"scrypt$16384$8$1${salt}$",
        f"scrypt$16384$8$1${salt}$!!!!",
        f"scrypt$16384$8$1${salt}$caf\u00e9",
        f"scrypt$ 16384$8$1${salt}${digest}",
        f"scrypt$-1$8$1${salt}${digest}",
        "x" * 10_000,
    ]
    for stored in bad:
        assert not verify_password(PASSWORD, stored), stored
        assert password_needs_rehash(stored)
    assert not verify_password(PASSWORD, None)  # type: ignore[arg-type]
    assert not verify_password(None, good)  # type: ignore[arg-type]
    assert not verify_password("a" * 100_000, good)


def test_needs_rehash_on_weaker_parameters() -> None:
    stored = hash_password(PASSWORD, FAST)
    assert password_needs_rehash(stored)
    assert not password_needs_rehash(stored, FAST)
    assert password_needs_rehash(stored, replace(FAST, p=2))
