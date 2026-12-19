import os
import struct
import sys
import zlib
from io import BytesIO
from pathlib import Path

import pytest
from fpdf import FPDF
from guidance_domain import PageQuality, TextSource
from guidance_ingestion import (
    NoTextLayer,
    OcrFailed,
    OcrTimeout,
    OcrUnavailable,
    TesseractOcr,
    UnreadableDocument,
    extract_fields,
    extract_text,
    images,
    segment_clauses,
)
from guidance_ingestion.testing import FakeOcr, fake_policy_pdf, fake_words
from guidance_llm import FakeGateway
from PIL import Image, ImageDraw, ImageFilter, ImageFont

PDF, PNG, JPEG = "application/pdf", "image/png", "image/jpeg"
LINES = (
    "FAKE POLICY SCHEDULE\n"
    "This is a fake document for software tests only.\n"
    "Policy Number: FAKE-0042\n"
    "Sum Insured: Rs. 5,00,000"
)


def _page(text: str = LINES, size=(1600, 1200), fg=0, bg=255) -> Image.Image:
    img = Image.new("L", size, bg)
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=44)
    for n, line in enumerate(text.split("\n")):
        draw.text((80, 80 + n * 90), line, fill=fg, font=font)
    return img


def _bytes(img: Image.Image, fmt: str = "PNG", **kw) -> bytes:
    buf = BytesIO()
    img.save(buf, fmt, **kw)
    return buf.getvalue()


def _pdf(*pages) -> bytes:
    """Each page: a str (text layer) or (image, fraction of the page covered[, text])."""
    pdf = FPDF(unit="pt", format=(612, 792))
    pdf.set_auto_page_break(auto=False)
    pdf.set_font("Helvetica", size=12)
    for page in pages:
        pdf.add_page()
        if isinstance(page, str):
            pdf.multi_cell(0, 16, page)
            continue
        img, frac = page[0], page[1]
        pdf.image(img, x=0, y=0, w=612 * frac, h=792 * frac)
        if len(page) > 2:
            pdf.multi_cell(0, 16, page[2])
    return bytes(pdf.output())


def _ocr() -> FakeOcr:
    return FakeOcr([fake_words(LINES)])


def test_ocr_none_keeps_todays_behaviour():
    with pytest.raises(NoTextLayer):
        extract_text(_bytes(_page()), PNG)
    with pytest.raises(NoTextLayer):
        extract_text(_pdf((_page(), 1.0)), PDF)
    doc = extract_text(fake_policy_pdf(1), PDF)
    assert all(p.source == "text_layer" and p.quality == "good" for p in doc.pages)
    assert all(p.confidence is None and p.words == () and p.reasons == () for p in doc.pages)


def test_text_layer_pdf_never_calls_ocr():
    ocr = FakeOcr([])
    doc = extract_text(fake_policy_pdf(2), PDF, ocr=ocr)
    assert not ocr.calls and doc == extract_text(fake_policy_pdf(2), PDF)


def test_mixed_pdf_is_decided_per_page():
    ocr = _ocr()
    text = "This page has a real text layer with plenty of words."
    doc = extract_text(_pdf(text, (_page(), 1.0)), PDF, ocr=ocr)
    assert [p.source for p in doc.pages] == [TextSource.text_layer, TextSource.ocr]
    assert [p.number for p in doc.pages] == [1, 2]
    assert len(ocr.calls) == 1
    assert doc.pages[1].quality is PageQuality.good
    assert "Policy Number: FAKE-0042" in doc.pages[1].text


def test_invisible_layer_over_a_full_page_image_is_not_trusted():
    bad = "Garbled scanner layer Policy Number FAKE-9999 lorem ipsum"
    doc = extract_text(_pdf((_page(), 1.0, bad)), PDF, ocr=_ocr())
    assert doc.pages[0].source == "ocr" and "FAKE-9999" not in doc.pages[0].text


def test_small_logo_does_not_make_a_text_page_a_scan():
    ocr = FakeOcr([])
    text = "A real text layer page with a small logo on it."
    doc = extract_text(_pdf((_page(), 0.3, text)), PDF, ocr=ocr)
    assert doc.pages[0].source == "text_layer" and not ocr.calls


def test_word_offsets_and_boxes_survive_tidy_and_segmentation():
    ocr = FakeOcr([fake_words("2. Coverage\nThe fake plan covers\ninvented costs only.")])
    page = extract_text(_bytes(_page()), PNG, ocr=ocr).pages[0]
    assert page.text == "2. Coverage\nThe fake plan covers invented costs only."
    assert page.words
    for w in page.words:
        assert page.text[w.start : w.end] == w.text
        assert all(0 <= v <= 1 for v in w.bbox)
    clauses = segment_clauses(extract_text(_bytes(_page()), PNG, ocr=_ocr()))
    assert "Policy Number: FAKE-0042" in " ".join(c.text for c in clauses)


async def test_field_confidence_is_the_lowest_word_in_the_value_span():
    words = fake_words(LINES, override={"Rs.": 91, "5,00,000": 55, "Sum": 10})
    doc = extract_text(_bytes(_page()), PNG, ocr=FakeOcr([words]))
    reply = {
        "sum_insured": {"value": "Rs. 5,00,000", "page": 1, "quote": "Sum Insured: Rs. 5,00,000"}
    }
    res = {r.name: r for r in await extract_fields(doc, FakeGateway([reply]))}
    field = res["sum_insured"]
    assert field.read_by is TextSource.ocr and field.confidence == 55
    span = [w for w in doc.pages[0].words if w.text in ("Rs.", "5,00,000")]
    assert field.bbox == (
        min(w.bbox[0] for w in span),
        min(w.bbox[1] for w in span),
        max(w.bbox[2] for w in span),
        max(w.bbox[3] for w in span),
    )
    assert res["policy_number"].confidence is None and res["policy_number"].bbox is None


async def test_text_layer_fields_have_no_confidence_or_box():
    doc = extract_text(fake_policy_pdf(1), PDF)
    res = await extract_fields(doc, FakeGateway([{}]))
    assert all((r.read_by, r.confidence, r.bbox) == ("text_layer", None, None) for r in res)


@pytest.mark.parametrize(
    ("words", "quality", "reason"),
    [
        (fake_words(LINES, confidence=30), "unreadable", "low_confidence"),
        (fake_words(LINES, confidence=65), "poor", "low_confidence"),
        ([], "unreadable", "no_text"),
        (
            fake_words("पॉलिसी संख्या बीमा राशि पॉलिसीधारक का नाम"),
            "unreadable",
            "unsupported_script",
        ),
    ],
)
def test_quality_from_the_reading(words, quality, reason):
    page = extract_text(_bytes(_page()), PNG, ocr=FakeOcr([words])).pages[0]
    assert page.quality == quality and reason in page.reasons
    if quality == "unreadable":
        assert page.text == "" and page.words == ()  # nothing to index or extract from


def test_non_latin_script_detected_by_the_engine():
    ocr = FakeOcr([fake_words(LINES, confidence=45)], script=("Devanagari", 5.0))
    page = extract_text(_bytes(_page()), PNG, ocr=ocr).pages[0]
    assert page.quality == "unreadable" and "unsupported_script" in page.reasons


@pytest.mark.parametrize(
    ("img", "reason"),
    [
        (_page(size=(900, 700)), "low_resolution"),
        (_page(fg=0, bg=60), "dark"),
        (_page(fg=180, bg=215), "low_contrast"),
        (_page().filter(ImageFilter.GaussianBlur(5)), "blurry"),
    ],
)
def test_quality_from_the_image(img, reason):
    page = extract_text(_bytes(img), PNG, ocr=_ocr()).pages[0]
    assert reason in page.reasons and page.quality == "poor"


def test_clean_page_is_good():
    page = extract_text(_bytes(_page()), PNG, ocr=_ocr()).pages[0]
    assert (page.quality, page.reasons, page.confidence) == ("good", (), 96)


def test_exif_orientation_is_applied():
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees clockwise to view
    ocr = _ocr()
    extract_text(_bytes(_page(size=(1600, 1100)), "JPEG", exif=exif), JPEG, ocr=ocr)
    assert Image.open(BytesIO(ocr.calls[0])).size == (1100, 1600)


def test_large_image_is_downscaled():
    ocr = _ocr()
    extract_text(_bytes(_page(size=(6000, 3000))), PNG, ocr=ocr)
    assert max(Image.open(BytesIO(ocr.calls[0])).size) <= images.MAX_LONG_SIDE


def test_pdf_render_is_capped_for_a_giant_page():
    pdf = FPDF(unit="pt", format=(14000, 14000))
    pdf.add_page()
    pdf.image(_page(), x=0, y=0, w=14000, h=14000)
    ocr = _ocr()
    extract_text(bytes(pdf.output()), PDF, ocr=ocr)
    w, h = Image.open(BytesIO(ocr.calls[0])).size
    assert w * h <= images.MAX_RENDER_PIXELS and max(w, h) <= images.MAX_LONG_SIDE


def _png_header(width: int, height: int) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(kind + body)
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    idat = chunk(b"IDAT", zlib.compress(b"\0" * 100))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + idat


@pytest.mark.parametrize(
    ("data", "ctype"),
    [
        (_png_header(100_000, 100_000), PNG),
        (_png_header(8000, 8000), PNG),
        (_bytes(_page(), "JPEG")[:2000], JPEG),
        (b"not an image", PNG),
        (_bytes(_page(), "JPEG"), PNG),
        (b"not a pdf", PDF),
        (b"GIF89a", "image/gif"),
    ],
    ids=["bomb", "over-limit", "truncated", "garbage", "mislabelled", "bad-pdf", "gif"],
)
def test_hostile_or_broken_input_is_unreadable(data, ctype):
    ocr = FakeOcr([])
    with pytest.raises(UnreadableDocument):
        extract_text(data, ctype, ocr=ocr)
    assert not ocr.calls


def test_too_many_pages_is_refused():
    with pytest.raises(UnreadableDocument):
        extract_text(_pdf(*["text"] * 41), PDF, ocr=FakeOcr([]))


def test_engine_error_propagates():
    with pytest.raises(OcrTimeout):
        extract_text(_bytes(_page()), PNG, ocr=FakeOcr([OcrTimeout("t")]))


@pytest.mark.parametrize("lines", [1, 2])
def test_a_sparse_sharp_page_is_not_flagged(lines):
    img = _page("\n".join(["Policy Number: FAKE-0042 for tests"] * lines), size=(2480, 3508))
    page = extract_text(_bytes(img), PNG, ocr=_ocr()).pages[0]
    assert page.reasons == ()


def test_a_page_with_thousands_of_objects_is_read_from_the_picture():
    pdf = FPDF(unit="pt", format=(612, 792))
    pdf.add_page()
    pdf.set_font("Helvetica", size=8)
    for n in range(5200):
        pdf.text(10 + n % 50 * 11, 10 + n // 50 * 7, "ab")
    doc = extract_text(bytes(pdf.output()), PDF, ocr=_ocr())
    assert doc.pages[0].source == "ocr"


def test_self_referencing_page_tree_is_unreadable():
    body = (
        b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[2 0 R]/Count 1>>endobj\n"
        b"trailer<</Root 1 0 R>>\n%%EOF"
    )
    with pytest.raises(UnreadableDocument):
        extract_text(body, PDF, ocr=FakeOcr([]))


# --- the subprocess adapter, with a stand-in script instead of tesseract ---------------------

posix = pytest.mark.skipif(os.name != "posix", reason="needs a POSIX shebang script")


def _script(tmp_path: Path, body: str) -> str:
    path = tmp_path / "fake-tesseract"
    path.write_text(f"#!{sys.executable}\nimport os, sys, time\n{body}\n")
    path.chmod(0o700)
    return str(path)


def _work(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    return work


@posix
def test_adapter_uses_fixed_args_and_a_clean_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://fake")
    seen = tmp_path / "seen"
    body = (
        f"open({str(seen)!r}, 'w').write(repr((sys.argv[3:], sorted(os.environ))))\n"
        "h = 'level\\tpage\\tblock\\tpar\\tline\\tword\\tl\\tt\\tw\\th\\tconf\\ttext\\n'\n"
        "r = '5\\t1\\t1\\t1\\t1\\t1\\t10\\t20\\t30\\t10\\t91.5\\t\"Fake\\n'\n"
        "open(sys.argv[2] + '.tsv', 'w').write(h + r)"
    )
    work = _work(tmp_path)
    engine = TesseractOcr(binary=_script(tmp_path, body), temp_dir=str(work))
    [word] = engine.read(b"png", lang="eng", timeout_s=20)
    assert (word.text, word.confidence, word.bbox) == ('"Fake', 91.5, (10, 20, 40, 30))
    text = seen.read_text()
    assert "['-l', 'eng', '--psm', '1', 'tsv']" in text
    assert "DATABASE_URL" not in text and "OMP_THREAD_LIMIT" in text
    assert list(work.iterdir()) == []


@posix
@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("time.sleep(30)", OcrTimeout),
        ("print('SECRET-TEXT', file=sys.stderr); sys.exit(1)", OcrFailed),
        ("open(sys.argv[2] + '.tsv', 'w').write('x' * 6_000_000)", OcrFailed),
        ("pass", OcrFailed),
    ],
    ids=["hang", "crash", "flood", "silent"],
)
def test_adapter_failures_clean_up_and_say_nothing(tmp_path, body, error, caplog):
    work = _work(tmp_path)
    engine = TesseractOcr(binary=_script(tmp_path, body), temp_dir=str(work))
    with pytest.raises(error) as info:
        engine.read(b"png", lang="eng", timeout_s=2)
    assert "SECRET" not in str(info.value) + caplog.text
    assert str(tmp_path) not in str(info.value)
    assert info.value.__cause__ is None
    assert list(work.iterdir()) == []


def test_missing_engine_and_bad_language():
    with pytest.raises(OcrUnavailable):
        TesseractOcr(binary="no-such-binary-xyz").read(b"png", lang="eng", timeout_s=1)
    with pytest.raises(ValueError):
        TesseractOcr().read(b"png", lang="eng; rm", timeout_s=1)


# --- real Tesseract ---------------------------------------------------------------------------


@pytest.mark.ocr
def test_real_tesseract_names_the_script():
    img = _page(LINES + "\nThe insured person may claim for invented hospital costs." * 4)
    script = TesseractOcr().detect_script(images.to_png(img), timeout_s=30)
    assert script is not None and script[0] == "Latin"


@pytest.mark.ocr
@pytest.mark.parametrize("turn", [0, 90, 180, 270])
def test_real_tesseract_reads_a_page_at_any_orientation(turn):
    more = "\nThe insured person may claim for invented hospital costs." * 4
    img = _page(LINES + more)
    page = extract_text(_bytes(img.rotate(turn, expand=True)), PNG, ocr=TesseractOcr()).pages[0]
    assert page.quality == "good", (page.quality, page.reasons, page.confidence)
    assert "FAKE-0042" in page.text and "5,00,000" in page.text
    for w in page.words:
        assert page.text[w.start : w.end] == w.text


@pytest.mark.ocr
def test_real_tesseract_on_a_scanned_pdf():
    doc = extract_text(_pdf((_page(size=(1700, 2200)), 1.0)), PDF, ocr=TesseractOcr())
    assert doc.pages[0].source == "ocr" and "Policy Number: FAKE-0042" in doc.pages[0].text


@pytest.mark.ocr
def test_real_tesseract_blank_page_is_unreadable():
    blank = Image.new("L", (1600, 1200), 255)
    page = extract_text(_bytes(blank), PNG, ocr=TesseractOcr()).pages[0]
    assert page.quality == "unreadable" and "no_text" in page.reasons


@pytest.mark.ocr
def test_real_tesseract_version():
    assert TesseractOcr().version().startswith("tesseract 5")
