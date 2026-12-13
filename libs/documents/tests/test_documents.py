import hashlib
import io
import struct
import threading
import zlib
from pathlib import Path

import pytest
from guidance_core.errors import NotFoundError, ValidationError
from guidance_documents import (
    DocKind,
    DocStatus,
    LocalBlobStore,
    UploadLimits,
    UploadRejected,
    scan,
    set_scanner,
    validate_upload,
)
from pypdf import PdfWriter


def make_pdf(pages: int = 1, password: str | None = None) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=72, height=72)
    if password:
        w.encrypt(password)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def make_png(width: int = 2, height: int = 2) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    chunk = struct.pack(">I", 13) + b"IHDR" + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))
    return b"\x89PNG\r\n\x1a\n" + chunk + b"\x00" * 12


def make_jpeg(width: int = 2, height: int = 2) -> bytes:
    sof = struct.pack(">BHHB", 8, height, width, 1) + b"\x01\x11\x00"
    return (
        b"\xff\xd8\xff\xe0\x00\x04ab"
        + b"\xff\xc0"
        + struct.pack(">H", len(sof) + 2)
        + sof
        + b"\xff\xd9"
    )


def code_of(data: bytes, declared: str | None = None, **kw: int) -> str:
    with pytest.raises(UploadRejected) as ei:
        validate_upload(data, declared, UploadLimits(**kw)) if kw else validate_upload(
            data, declared
        )
    return ei.value.code


def test_enums():
    assert DocStatus.NEEDS_REVIEW == "needs_review"
    assert DocKind.CLAIM_FORM == "claim_form"


def test_valid_pdf():
    data = make_pdf(3)
    v = validate_upload(data, "application/pdf")
    assert (v.content_type, v.page_count, v.size_bytes) == ("application/pdf", 3, len(data))
    assert v.sha256 == hashlib.sha256(data).hexdigest()


def test_declared_none_and_params_ok():
    assert validate_upload(make_pdf(), None).page_count == 1
    assert validate_upload(make_pdf(), "Application/PDF; charset=x").page_count == 1


def test_png_and_jpeg_are_one_page():
    assert validate_upload(make_png(), "image/png").page_count == 1
    v = validate_upload(make_jpeg(), "image/jpg")
    assert (v.content_type, v.page_count) == ("image/jpeg", 1)


def test_empty_and_too_large():
    assert code_of(b"") == "empty"
    assert code_of(make_pdf(), None, max_bytes=10) == "too_large"


def test_size_checked_before_parsing():
    assert code_of(b"%PDF-" + b"x" * 100, None, max_bytes=50) == "too_large"


def test_unsupported_and_executable_declared_pdf():
    assert code_of(b"hello world", "text/plain") == "unsupported_type"
    assert code_of(b"MZ\x90\x00" + b"\x00" * 50, "application/pdf") == "unsupported_type"
    assert code_of(b"\x7fELF" + b"\x00" * 50, "application/pdf") == "unsupported_type"


def test_type_mismatch():
    assert code_of(make_png(), "application/pdf") == "type_mismatch"
    assert code_of(make_pdf(), "image/png") == "type_mismatch"


def test_page_limit():
    assert validate_upload(make_pdf(40), None).page_count == 40
    assert code_of(make_pdf(41), None) == "too_many_pages"


def test_encrypted():
    assert code_of(make_pdf(1, password="secret"), None) == "encrypted"


def test_malformed_pdfs():
    good = make_pdf(2)
    assert code_of(good[: len(good) // 2], None) == "malformed"
    assert code_of(b"%PDF-1.7\n" + b"garbage" * 20, None) == "malformed"


def test_malformed_images_and_bombs():
    assert code_of(b"\x89PNG\r\n\x1a\n" + b"junk" * 10, None) == "malformed"
    assert code_of(make_png(60000, 60000), None) == "malformed"
    assert code_of(make_png(0, 5), None) == "malformed"
    assert code_of(b"\xff\xd8\xff" + b"\x00" * 20, None) == "malformed"
    assert code_of(make_jpeg(60000, 60000), None) == "malformed"


def test_error_never_contains_input():
    secret = b"SECRET-POLICY-TEXT"
    for data, declared in [
        (b"%PDF-1.7\n" + secret * 5, None),
        (secret, "application/pdf"),
        (b"\x89PNG\r\n\x1a\n" + secret, None),
    ]:
        with pytest.raises(UploadRejected) as ei:
            validate_upload(data, declared)
        text = f"{ei.value} {ei.value!r} {ei.value.message} {ei.value.args}"
        assert secret.decode() not in text
        assert isinstance(ei.value, ValidationError)
        assert ei.value.status == 422


def test_scan_hook():
    scan(b"anything")  # default no-op

    def bad(_: bytes) -> None:
        raise UploadRejected("infected")

    set_scanner(bad)
    try:
        assert code_of(make_pdf(), None) == "infected"
    finally:
        set_scanner(None)
    assert validate_upload(make_pdf(), None).page_count == 1


# ---- blob store ----


def test_put_get_delete_with_random_keys(tmp_path: Path):
    s = LocalBlobStore(tmp_path / "blobs")
    k1, k2 = s.put(b"abc"), s.put(b"abc")
    # one blob per upload: identical bytes never share a key (no cross-user sharing or dedup)
    assert k1 != k2
    assert k1 != hashlib.sha256(b"abc").hexdigest()
    assert s.get(k1) == b"abc" and s.get(k2) == b"abc"
    s.delete(k1)
    s.delete(k1)  # idempotent
    with pytest.raises(NotFoundError):
        s.get(k1)
    assert s.get(k2) == b"abc"  # deleting one upload never touches another
    s.delete(k2)
    assert [p for p in (tmp_path / "blobs").rglob("*") if p.is_file()] == []


def test_missing_key_not_found(tmp_path: Path):
    with pytest.raises(NotFoundError):
        LocalBlobStore(tmp_path).get("0" * 64)


@pytest.mark.parametrize(
    "key",
    [
        "../x",
        "../" + "a" * 61,
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        "..\\" + "a" * 61,
        "a" * 64 + "\n",
        "A" * 64,
        "a" * 63,
        "a" * 65,
        "",
        "ab/" + "a" * 61,
        "g" * 64,
    ],
)
def test_bad_keys_rejected(tmp_path: Path, key: str):
    s = LocalBlobStore(tmp_path)
    for op in (s.get, s.delete):
        with pytest.raises(ValidationError) as ei:
            op(key)
        assert key not in str(ei.value) or key == ""


def test_concurrent_puts_same_bytes(tmp_path: Path):
    s = LocalBlobStore(tmp_path)
    data = b"x" * 100_000
    keys: list[str] = []
    errs: list[BaseException] = []

    def work() -> None:
        try:
            keys.append(s.put(data))
        except BaseException as e:  # noqa: BLE001
            errs.append(e)

    ts = [threading.Thread(target=work) for _ in range(16)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs
    assert len(set(keys)) == 16  # every upload gets its own blob
    assert all(s.get(k) == data for k in keys)
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert len(files) == 16
