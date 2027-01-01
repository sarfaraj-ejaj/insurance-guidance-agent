"""Staff password hashing with scrypt (standard library only).

Stored form: ``scrypt$n$r$p$base64(salt)$base64(digest)``. Parameters travel with the hash so they
can be raised later; ``password_needs_rehash`` tells the caller when to re-hash after a login.
Passwords are NFKC-normalised so different keyboards give the same bytes. Verification never
raises: bad input or a damaged stored value returns False, and no error carries the password.
"""

import base64
import hashlib
import hmac
import secrets
import unicodedata
from dataclasses import dataclass
from typing import Literal

PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_LENGTH = 128
MIN_DISTINCT_CHARACTERS = 5
SALT_BYTES = 16
DIGEST_BYTES = 32
# Bounds apply to stored values too, so a tampered row cannot exhaust memory or CPU.
MAX_SCRYPT_MEMORY = 256 * 1024 * 1024
_MAX_STORED_LENGTH = 256

PasswordProblem = Literal["invalid", "too_short", "too_long", "too_repetitive", "contains_username"]


@dataclass(frozen=True)
class ScryptParams:
    n: int = 2**16  # 64 MiB with r=8
    r: int = 8
    p: int = 2


DEFAULT_SCRYPT = ScryptParams()


def _allowed(params: ScryptParams) -> bool:
    n, r, p = params.n, params.r, params.p
    return (
        2**14 <= n <= 2**20
        and n & (n - 1) == 0
        and 8 <= r <= 32
        and 1 <= p <= 16
        and 128 * r * n <= MAX_SCRYPT_MEMORY
    )


def _normalise(password: str) -> str:
    return unicodedata.normalize("NFKC", password)


def _derive(password: str, salt: bytes, params: ScryptParams) -> bytes:
    return hashlib.scrypt(
        _normalise(password).encode("utf-8"),
        salt=salt,
        n=params.n,
        r=params.r,
        p=params.p,
        # OpenSSL's default limit (32 MiB) is below our parameters.
        maxmem=128 * params.r * (params.n + params.p + 2),
        dklen=DIGEST_BYTES,
    )


def password_problem(password: str, *, username: str = "") -> PasswordProblem | None:
    """Why a new password is refused, or None. A code only, never the password."""
    text = _normalise(password)
    try:
        text.encode("utf-8")
    except UnicodeError:
        return "invalid"
    if len(text) < PASSWORD_MIN_LENGTH:
        return "too_short"
    if len(text) > PASSWORD_MAX_LENGTH:
        return "too_long"
    if len(set(text)) < MIN_DISTINCT_CHARACTERS:
        return "too_repetitive"
    name = _normalise(username).casefold()
    if len(name) >= 3 and name in text.casefold():
        return "contains_username"
    return None


def hash_password(password: str, params: ScryptParams = DEFAULT_SCRYPT) -> str:
    """Hash a new password. Raises ValueError (without the password) if it or ``params`` is bad."""
    problem = password_problem(password)
    if problem is not None:
        raise ValueError(f"password refused: {problem}")
    if not _allowed(params):
        raise ValueError("scrypt parameters out of bounds")
    salt = secrets.token_bytes(SALT_BYTES)
    encoded = (base64.b64encode(v).decode("ascii") for v in (salt, _derive(password, salt, params)))
    return "$".join(("scrypt", str(params.n), str(params.r), str(params.p), *encoded))


def _parse(stored: str) -> tuple[ScryptParams, bytes, bytes] | None:
    if len(stored) > _MAX_STORED_LENGTH or not stored.isascii():
        return None
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt" or not all(v.isdigit() for v in parts[1:4]):
        return None
    try:
        salt, digest = (base64.b64decode(v, validate=True) for v in parts[4:])
    except ValueError:
        return None
    params = ScryptParams(int(parts[1]), int(parts[2]), int(parts[3]))
    if not _allowed(params) or len(salt) != SALT_BYTES or len(digest) != DIGEST_BYTES:
        return None
    return params, salt, digest


def verify_password(password: str, stored: str) -> bool:
    try:
        if not isinstance(password, str) or not isinstance(stored, str):
            return False
        parsed = _parse(stored)
        # No new password can be longer, so do not spend time normalising a huge input.
        if parsed is None or len(password) > 4 * PASSWORD_MAX_LENGTH:
            return False
        params, salt, digest = parsed
        return hmac.compare_digest(_derive(password, salt, params), digest)
    except (ValueError, UnicodeError):
        return False


def password_needs_rehash(stored: str, params: ScryptParams = DEFAULT_SCRYPT) -> bool:
    parsed = _parse(stored)
    return parsed is None or parsed[0] != params
