import base64
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from guidance_auth import (
    TotpAlgorithm,
    new_totp_secret,
    totp_code,
    totp_secret_base32,
    totp_secret_from_base32,
    totp_uri,
    verify_totp,
)

# RFC 6238 appendix B (public test vectors, not secrets).
SEEDS: dict[TotpAlgorithm, bytes] = {
    "sha1": b"12345678901234567890",
    "sha256": b"12345678901234567890123456789012",
    "sha512": b"1234567890123456789012345678901234567890123456789012345678901234",
}
VECTORS = [
    (59, "94287082", "46119246", "90693936"),
    (1111111109, "07081804", "68084774", "25091201"),
    (1111111111, "14050471", "67062674", "99943326"),
    (1234567890, "89005924", "91819424", "93441116"),
    (2000000000, "69279037", "90698825", "38618901"),
    (20000000000, "65353130", "77737706", "47863826"),
]
SECRET = SEEDS["sha1"]
NOW = datetime.fromtimestamp(1111111111, UTC)  # step 37037037
STEP = 1111111111 // 30


def at(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


@pytest.mark.parametrize(("t", "sha1", "sha256", "sha512"), VECTORS)
def test_rfc_6238_vectors(t: int, sha1: str, sha256: str, sha512: str) -> None:
    wanted: list[tuple[TotpAlgorithm, str]] = [
        ("sha1", sha1),
        ("sha256", sha256),
        ("sha512", sha512),
    ]
    for algorithm, want in wanted:
        assert totp_code(SEEDS[algorithm], at(t), digits=8, algorithm=algorithm) == want


def test_six_digit_default() -> None:
    assert totp_code(SECRET, at(59)) == "287082"
    assert totp_code(SECRET, at(1111111109)) == "081804"


def test_accepts_current_and_adjacent_steps_only() -> None:
    for offset in (-1, 0, 1):
        code = totp_code(SECRET, NOW + timedelta(seconds=30 * offset))
        assert verify_totp(SECRET, code, NOW, None) == STEP + offset
    for offset in (-2, 2):
        code = totp_code(SECRET, NOW + timedelta(seconds=30 * offset))
        assert verify_totp(SECRET, code, NOW, None) is None


def test_replay_and_older_step_rejected() -> None:
    code = totp_code(SECRET, NOW)
    used = verify_totp(SECRET, code, NOW, None)
    assert used == STEP
    assert verify_totp(SECRET, code, NOW, used) is None
    assert verify_totp(SECRET, code, NOW + timedelta(seconds=30), used) is None
    previous = totp_code(SECRET, NOW - timedelta(seconds=30))
    assert verify_totp(SECRET, previous, NOW, used) is None
    following = totp_code(SECRET, NOW + timedelta(seconds=30))
    assert verify_totp(SECRET, following, NOW, used) == STEP + 1


def test_spaces_are_ignored() -> None:
    code = totp_code(SECRET, NOW)
    assert verify_totp(SECRET, f" {code[:3]} {code[3:]} ", NOW, None) == STEP


@pytest.mark.parametrize("code", ["", "12345", "1234567", "abcdef", "١٢٣٤٥٦", "1" * 10_000])
def test_bad_code_is_none(code: str) -> None:
    assert verify_totp(SECRET, code, NOW, None) is None


def test_fails_closed() -> None:
    code = totp_code(SECRET, NOW)
    assert verify_totp(b"", totp_code(SECRET, NOW), NOW, None) is None
    assert verify_totp(b"short", code, NOW, None) is None
    assert verify_totp(SECRET, code, NOW.replace(tzinfo=None), None) is None
    assert verify_totp(SECRET, None, NOW, None) is None  # type: ignore[arg-type]
    assert verify_totp(SECRET, "000000", at(0), None) is None


def test_secret_and_uri() -> None:
    secret = new_totp_secret()
    assert len(secret) == 20 and secret != new_totp_secret()
    text = totp_secret_base32(secret)
    assert "=" not in text and base64.b32decode(text) == secret
    uri = urlsplit(totp_uri(secret, "reviewer one", issuer="Fictional Library"))
    assert (uri.scheme, uri.netloc) == ("otpauth", "totp")
    assert uri.path == "/Fictional%20Library:reviewer%20one"
    assert parse_qs(uri.query) == {
        "secret": [text],
        "issuer": ["Fictional Library"],
        "algorithm": ["SHA1"],
        "digits": ["6"],
        "period": ["30"],
    }


def test_stored_base32_secret_reads_back() -> None:
    secret = new_totp_secret()
    assert totp_secret_from_base32(totp_secret_base32(secret)) == secret
    for bad in ("not base32!", "A", ""):
        assert totp_secret_from_base32(bad) == b""
