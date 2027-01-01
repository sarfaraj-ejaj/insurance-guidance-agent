"""Time-based one-time codes, RFC 6238 (standard library only).

Defaults are what authenticator apps support: HMAC-SHA1, 6 digits, 30 seconds. ``verify_totp``
returns the matched time step; the caller must store it and pass it back as ``last_used_step``,
so each code works once. Store it with a compare-and-set (``WHERE last_step < new``), otherwise
two parallel logins can both use one code.
"""

import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime
from typing import Literal
from urllib.parse import quote, urlencode

TOTP_DIGITS = 6
TOTP_PERIOD_SECONDS = 30
TOTP_WINDOW_STEPS = 1  # accept one step either side, for clock drift
TOTP_SECRET_BYTES = 20
_MIN_SECRET_BYTES = 16  # RFC 4226 minimum
_CODE = re.compile(rf"[0-9]{{{TOTP_DIGITS}}}")
_MAX_CODE_LENGTH = 16

TotpAlgorithm = Literal["sha1", "sha256", "sha512"]
_HASHES = {"sha1": hashlib.sha1, "sha256": hashlib.sha256, "sha512": hashlib.sha512}


def new_totp_secret() -> bytes:
    return secrets.token_bytes(TOTP_SECRET_BYTES)


def totp_secret_base32(secret: bytes) -> str:
    """For typing into an authenticator app. As sensitive as the secret itself."""
    return base64.b32encode(secret).decode("ascii").rstrip("=")


def totp_secret_from_base32(text: str) -> bytes:
    """The stored form (``totp_secret_base32``) back to bytes; ``b""`` (never verifies) if bad."""
    try:
        return base64.b32decode(text + "=" * (-len(text) % 8))
    except ValueError:  # includes binascii.Error and non-ASCII text
        return b""


def totp_uri(secret: bytes, account: str, *, issuer: str) -> str:
    """``otpauth://`` enrolment URI. Contains the secret: show once, never log."""
    query = urlencode(
        {
            "secret": totp_secret_base32(secret),
            "issuer": issuer,
            "algorithm": "SHA1",
            "digits": TOTP_DIGITS,
            "period": TOTP_PERIOD_SECONDS,
        },
        quote_via=quote,
    )
    return f"otpauth://totp/{quote(issuer, safe='')}:{quote(account, safe='')}?{query}"


def _code_for_step(secret: bytes, step: int, digits: int, algorithm: TotpAlgorithm) -> str:
    mac = hmac.new(secret, step.to_bytes(8, "big"), _HASHES[algorithm]).digest()
    offset = mac[-1] & 0x0F
    value = int.from_bytes(mac[offset : offset + 4], "big") & 0x7FFFFFFF
    return f"{value % 10**digits:0{digits}d}"


def totp_code(
    secret: bytes,
    at: datetime,
    *,
    digits: int = TOTP_DIGITS,
    algorithm: TotpAlgorithm = "sha1",
) -> str:
    """The code valid at ``at`` (timezone-aware)."""
    step = int(at.timestamp()) // TOTP_PERIOD_SECONDS
    return _code_for_step(secret, step, digits, algorithm)


def verify_totp(secret: bytes, code: str, now: datetime, last_used_step: int | None) -> int | None:
    """The time step ``code`` belongs to, or None if wrong, expired or already used."""
    if not isinstance(code, str) or len(code) > _MAX_CODE_LENGTH:
        return None
    given = code.replace(" ", "")
    if not _CODE.fullmatch(given) or len(secret) < _MIN_SECRET_BYTES or now.utcoffset() is None:
        return None
    current = int(now.timestamp()) // TOTP_PERIOD_SECONDS
    matched: int | None = None
    # Always check every step in the window, so timing does not show which one matched.
    for step in range(current - TOTP_WINDOW_STEPS, current + TOTP_WINDOW_STEPS + 1):
        if step < 0:
            continue
        expected = _code_for_step(secret, step, TOTP_DIGITS, "sha1")
        same = hmac.compare_digest(expected.encode("ascii"), given.encode("ascii"))
        if same and (last_used_step is None or step > last_used_step):
            matched = step
    return matched
