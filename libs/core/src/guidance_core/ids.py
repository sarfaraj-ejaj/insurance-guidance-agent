import secrets
import threading
import time

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32
_lock = threading.Lock()
_last_ms = -1
_last_rand = 0


def _encode(value: int, length: int) -> str:
    out = []
    for _ in range(length):
        out.append(_ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(out))


def new_id(prefix: str) -> str:
    """ULID-style id: ``<prefix>_<10 chars time><16 chars random>``.

    Strictly increasing within a process (random part is incremented in the same ms).
    """
    global _last_ms, _last_rand
    with _lock:
        ms = time.time_ns() // 1_000_000
        if ms <= _last_ms:
            ms = _last_ms
            _last_rand += 1
            if _last_rand >= 1 << 80:  # pragma: no cover - astronomically unlikely
                ms += 1
                _last_rand = secrets.randbits(79)
        else:
            _last_rand = secrets.randbits(79)  # top bit clear leaves headroom to increment
        _last_ms = ms
        return f"{prefix}_{_encode(ms, 10)}{_encode(_last_rand, 16)}"
