"""One-time codes and phone/token hashing (standard library only).

Codes: HMAC-SHA256(pepper, salt || code). The pepper lives outside the database, so a database
dump alone cannot be brute forced over the 10^6 code space. Phone numbers use a different key.
Session tokens use plain SHA-256 because they carry 256 bits of entropy: there is nothing to
brute force, so no salt or key is needed and the hash gives an indexable lookup value.
Nothing here raises on bad input; failures return False.
"""

import hashlib
import hmac
import secrets

CODE_DIGITS = 6
TOKEN_PREFIX = "gs_"  # noqa: S105 (a public prefix, not a secret)


def new_code() -> str:
    """Six digits from ``secrets`` (never ``random``), zero padded."""
    return f"{secrets.randbelow(10**CODE_DIGITS):0{CODE_DIGITS}d}"


def new_salt() -> bytes:
    return secrets.token_bytes(16)


def hash_code(code: str, salt: bytes, pepper: bytes) -> str:
    return hmac.new(pepper, salt + code.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_code(code: str, salt: bytes, pepper: bytes, stored: str) -> bool:
    try:
        if not isinstance(code, str) or not isinstance(stored, str):
            return False
        computed = hash_code(code, salt, pepper)
        # compare bytes: compare_digest raises on non-ASCII str
        return hmac.compare_digest(computed.encode("ascii"), stored.encode("utf-8"))
    except (TypeError, ValueError, UnicodeError):
        return False


def hash_phone(e164: str, key: bytes) -> str:
    return hmac.new(key, e164.encode("utf-8"), hashlib.sha256).hexdigest()


def mint_token() -> tuple[str, str]:
    """Return ``(token, token_hash)``; token is ``gs_`` + 32 random bytes, urlsafe."""
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return token, hash_token(token)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()
