import io
import re

import pytest
from guidance_auth import (
    hash_code,
    hash_phone,
    hash_token,
    mask_phone,
    mint_token,
    new_code,
    normalise_phone_in,
    verify_code,
)

# Fixture range only: fake numbers, never sent anywhere.
VALID = {
    "+919999000001": "+919999000001",
    "919999000001": "+919999000001",
    "09999000001": "+919999000001",
    "9999000001": "+919999000001",
    "+91 99990-00001": "+919999000001",
    "(99990) 00001": "+919999000001",
    " +91-6999000001 ": "+916999000001",
    "7999000001": "+917999000001",
    "8999000001": "+918999000001",
}
INVALID = [
    "",
    " ",
    "+",
    "+91",
    "5999000001",
    "0999000001",
    "+14155550123",
    "+449999000001",
    "99990000",
    "99990000011",
    "999900000012",
    "0099999000001",
    "+0919999000001",
    "٩٩٩٩٠٠٠٠٠١٠",
    "９９９９０００００１",
    "+91９９９９０００００１",
    "99990abc01",
    "+91+9999000001",
    "9999000001+",
    "9" * 5000,
    "\x00",
    "+91 9999 000001 x",
]


@pytest.mark.parametrize(("raw", "want"), VALID.items())
def test_valid_forms(raw: str, want: str) -> None:
    assert normalise_phone_in(raw) == want


@pytest.mark.parametrize("raw", INVALID)
def test_invalid_forms(raw: str) -> None:
    assert normalise_phone_in(raw) is None


def test_non_str_does_not_raise() -> None:
    assert normalise_phone_in(None) is None  # type: ignore[arg-type]
    assert normalise_phone_in(9999000001) is None  # type: ignore[arg-type]


def test_mask_phone() -> None:
    assert mask_phone("+919999000001") == "*" * 11 + "01"
    assert mask_phone("1") == "*"
    assert mask_phone("") == ""


def test_code_format_and_not_constant() -> None:
    codes = [new_code() for _ in range(300)]
    assert all(re.fullmatch(r"[0-9]{6}", c) for c in codes)
    assert len(set(codes)) > 200


def test_hash_verify() -> None:
    salt, pepper = b"s" * 16, b"pepper"
    h = hash_code("123456", salt, pepper)
    assert re.fullmatch(r"[0-9a-f]{64}", h)
    assert verify_code("123456", salt, pepper, h)
    assert not verify_code("123457", salt, pepper, h)
    assert not verify_code("123456", b"t" * 16, pepper, h)
    assert not verify_code("123456", salt, b"other", h)


def test_salts_differ() -> None:
    assert hash_code("123456", b"a" * 16, b"p") != hash_code("123456", b"b" * 16, b"p")


@pytest.mark.parametrize("stored", ["", "zz", "é" * 64, "0" * 64])
def test_verify_garbage_never_raises(stored: str) -> None:
    assert verify_code("123456", b"s", b"p", stored) is False


def test_verify_non_ascii_code_and_bad_types() -> None:
    h = hash_code("123456", b"s", b"p")
    assert not verify_code("１２３４５６", b"s", b"p", h)
    assert not verify_code(None, b"s", b"p", h)  # type: ignore[arg-type]
    assert not verify_code("123456", b"s", b"p", None)  # type: ignore[arg-type]


def test_phone_hash_keyed() -> None:
    a = hash_phone("+919999000001", b"k1")
    assert a == hash_phone("+919999000001", b"k1")
    assert a != hash_phone("+919999000001", b"k2")
    assert a != hash_phone("+919999000002", b"k1")
    assert "9999000001" not in a


def test_token_mint_and_hash() -> None:
    t, h = mint_token()
    assert t.startswith("gs_") and len(t) >= 3 + 43
    assert re.fullmatch(r"[A-Za-z0-9_-]+", t[3:])
    assert h == hash_token(t) and re.fullmatch(r"[0-9a-f]{64}", h)
    assert t not in h
    assert mint_token()[0] != t
    assert hash_token(t) != hash_token(t + "x")
    assert hash_token("\ud800")  # lone surrogate must not raise


def test_console_sender_masks_number() -> None:
    from guidance_auth import ConsoleOtpSender

    buf = io.StringIO()
    ConsoleOtpSender(buf).send("+919999000001", "424242", purpose="login")
    out = buf.getvalue()
    assert "424242" in out and "9999000001" not in out and out.rstrip().endswith("424242")
    assert "01" in out
