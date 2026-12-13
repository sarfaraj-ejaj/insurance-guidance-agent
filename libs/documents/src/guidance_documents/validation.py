"""Validate untrusted uploads. Messages never contain file content or filenames."""

import hashlib
import io
import logging
import struct
from collections.abc import Callable
from dataclasses import dataclass

from guidance_core.errors import ValidationError
from pypdf import PdfReader

PDF = "application/pdf"
PNG = "image/png"
JPEG = "image/jpeg"

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_MESSAGES = {
    "empty": "The file is empty.",
    "too_large": "The file is too large.",
    "unsupported_type": "Only PDF, PNG and JPEG files are supported.",
    "type_mismatch": "The file content does not match its declared type.",
    "too_many_pages": "The document has too many pages.",
    "encrypted": "Password-protected files are not supported.",
    "malformed": "The file is damaged or cannot be read.",
    "infected": "The file was rejected by the security scan.",
}
_DECLARED_ALIASES = {"image/jpg": JPEG, "image/pjpeg": JPEG, "application/x-pdf": PDF}


class UploadRejected(ValidationError):  # noqa: N818 - name pinned by the slice plan
    """Upload refused. ``code`` is stable; the message is fixed text per code."""

    def __init__(self, code: str) -> None:
        super().__init__(_MESSAGES.get(code, "The file was rejected."), code=code)


@dataclass(frozen=True)
class UploadLimits:
    max_bytes: int = 10_000_000
    max_pages: int = 40
    # Decompression-bomb guard for images (not in the pinned shape; defaulted).
    max_image_pixels: int = 50_000_000


@dataclass(frozen=True)
class ValidatedUpload:
    content_type: str
    size_bytes: int
    page_count: int
    sha256: str


def _default_scan(data: bytes) -> None:
    """No-op. Malware scanning is a legal/security review item, see docs/SLICE-2.md."""


_scanner: Callable[[bytes], None] = _default_scan


def set_scanner(scanner: Callable[[bytes], None] | None) -> None:
    """Replace the scan hook; ``None`` restores the no-op. A scanner raises UploadRejected."""
    global _scanner
    _scanner = scanner or _default_scan


def scan(data: bytes) -> None:
    """Run the scan hook. Raises ``UploadRejected("infected")`` (or another code)."""
    _scanner(data)


def sniff_content_type(data: bytes) -> str | None:
    if data.startswith(b"%PDF-"):
        return PDF
    if data.startswith(_PNG_SIG):
        return PNG
    if data.startswith(b"\xff\xd8\xff"):
        return JPEG
    return None


def _normalise_declared(declared: str | None) -> str | None:
    if declared is None:
        return None
    base = declared.split(";", 1)[0].strip().lower()
    if not base:
        return None
    return _DECLARED_ALIASES.get(base, base)


def _pdf_pages(data: bytes, limits: UploadLimits) -> int:
    try:
        # Silence pypdf's own logging: it may echo fragments of the file.
        logging.getLogger("pypdf").setLevel(logging.CRITICAL)
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise UploadRejected("encrypted")
        # Page count comes from the page tree, before any page content is touched.
        count = len(reader.pages)
    except UploadRejected:
        raise
    except RecursionError:
        raise UploadRejected("malformed") from None
    except Exception:  # noqa: BLE001 - never let a parser error or message escape
        raise UploadRejected("malformed") from None
    if count < 1:
        raise UploadRejected("malformed")
    if count > limits.max_pages:
        raise UploadRejected("too_many_pages")
    return count


def _check_png(data: bytes, limits: UploadLimits) -> None:
    if len(data) < 33 or data[12:16] != b"IHDR":
        raise UploadRejected("malformed")
    width, height = struct.unpack(">II", data[16:24])
    if width == 0 or height == 0 or width * height > limits.max_image_pixels:
        raise UploadRejected("malformed")


def _check_jpeg(data: bytes, limits: UploadLimits) -> None:
    """Walk marker segments to the first SOF and bound the pixel count."""
    i, n = 2, len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            raise UploadRejected("malformed")
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if marker in (0x01, *range(0xD0, 0xDA)):
            i += 2
            continue
        seg_len = struct.unpack(">H", data[i + 2 : i + 4])[0]
        if seg_len < 2:
            raise UploadRejected("malformed")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if i + 9 > n:
                raise UploadRejected("malformed")
            height, width = struct.unpack(">HH", data[i + 5 : i + 9])
            if width == 0 or height == 0 or width * height > limits.max_image_pixels:
                raise UploadRejected("malformed")
            return
        if marker == 0xDA:
            break
        i += 2 + seg_len
    raise UploadRejected("malformed")


def validate_upload(
    data: bytes,
    declared_content_type: str | None,
    limits: UploadLimits = UploadLimits(),  # noqa: B008 - frozen dataclass, safe default
) -> ValidatedUpload:
    """Validate untrusted bytes. Size is checked before any parsing."""
    size = len(data)
    if size == 0:
        raise UploadRejected("empty")
    if size > limits.max_bytes:
        raise UploadRejected("too_large")
    detected = sniff_content_type(data)
    if detected is None:
        raise UploadRejected("unsupported_type")
    declared = _normalise_declared(declared_content_type)
    if declared is not None and declared != detected:
        raise UploadRejected("type_mismatch")
    if detected == PDF:
        pages = _pdf_pages(data, limits)
    else:
        if detected == PNG:
            _check_png(data, limits)
        else:
            _check_jpeg(data, limits)
        pages = 1
    scan(data)
    return ValidatedUpload(
        content_type=detected,
        size_bytes=size,
        page_count=pages,
        sha256=hashlib.sha256(data).hexdigest(),
    )
