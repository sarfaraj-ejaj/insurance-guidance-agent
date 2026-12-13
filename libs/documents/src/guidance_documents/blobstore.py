"""Blob storage. Keys are random 64-char hex (one blob per upload); no user-controlled paths."""

import contextlib
import os
import re
import secrets
import tempfile
from pathlib import Path
from typing import Protocol

from guidance_core.errors import NotFoundError, ValidationError

_KEY_RE = re.compile(r"[0-9a-f]{64}")


class BlobStore(Protocol):
    def put(self, data: bytes) -> str: ...
    def get(self, key: str) -> bytes: ...
    def delete(self, key: str) -> None: ...


def _check_key(key: object) -> str:
    if not isinstance(key, str) or _KEY_RE.fullmatch(key) is None:
        raise ValidationError("Invalid blob key.", code="invalid_blob_key")
    return key


class LocalBlobStore:
    def __init__(self, root: Path) -> None:
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _path(self, key: str) -> Path:
        key = _check_key(key)
        return self._root / key[:2] / key

    def put(self, data: bytes) -> str:
        """Store ``data`` under a fresh random key (never content-derived).

        Content-addressing would let two users share one blob, and row-level security stops the
        app from counting references across users, so deleting could not be done safely and a
        cross-user dedup side channel would exist. The content hash lives in the document row.
        """
        key = secrets.token_hex(32)
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")  # mode 0600
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)  # atomic; same content wins either way
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        return key

    def get(self, key: str) -> bytes:
        path = self._path(key)
        try:
            return path.read_bytes()
        except FileNotFoundError:
            raise NotFoundError("Blob not found.") from None

    def delete(self, key: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            self._path(key).unlink()
