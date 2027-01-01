"""Library jobs (Slice 9, D8): their own limits, page selection and the Devanagari share.

All text here is invented.
"""

from io import BytesIO

import pytest
from fpdf import FPDF
from guidance_ingestion import (
    LIBRARY_LIMITS,
    ExtractLimits,
    NoTextLayer,
    UnreadableDocument,
    devanagari_share,
    extract_text,
    mostly_devanagari,
)
from guidance_ingestion.testing import FakeOcr, fake_words
from PIL import Image

PDF, PNG = "application/pdf", "image/png"
WORDS = "An invented clause of the Fictional Insurance Authority."


def _pdf(*texts: str) -> bytes:
    pdf = FPDF(unit="pt", format=(612, 792))
    pdf.set_font("Helvetica", size=12)
    for text in texts:
        pdf.add_page()
        pdf.multi_cell(0, 16, text)
    return bytes(pdf.output())


def _numbered(count: int) -> bytes:
    return _pdf(*[f"Page number {n}. {WORDS}" for n in range(1, count + 1)])


def _png() -> bytes:
    buf = BytesIO()
    Image.new("L", (1600, 1200), 255).save(buf, "PNG")
    return buf.getvalue()


def test_library_limits_are_the_slice_9_values():
    expected = ExtractLimits(max_bytes=100 * 1024 * 1024, max_pages=300, max_chars=2_000_000)
    assert expected == LIBRARY_LIMITS


def test_defaults_are_unchanged():
    data = _numbered(41)
    assert len(extract_text(data, PDF).pages) == 41  # no page limit without OCR
    with pytest.raises(UnreadableDocument):
        extract_text(data, PDF, ocr=FakeOcr([]))  # 40 with OCR


@pytest.mark.parametrize("ocr", [None, FakeOcr([])], ids=["no-ocr", "ocr"])
def test_limits_replace_the_page_cap(ocr):
    data = _numbered(41)
    assert len(extract_text(data, PDF, ocr=ocr, limits=LIBRARY_LIMITS).pages) == 41
    with pytest.raises(UnreadableDocument):
        extract_text(data, PDF, ocr=ocr, limits=ExtractLimits(max_pages=40))


@pytest.mark.parametrize("ocr", [None, FakeOcr([])], ids=["no-ocr", "ocr"])
def test_character_and_byte_limits_refuse_and_never_cut(ocr):
    data = _numbered(3)
    total = sum(len(p.text) for p in extract_text(data, PDF).pages)
    ok = ExtractLimits(max_chars=total, max_bytes=len(data))
    assert len(extract_text(data, PDF, ocr=ocr, limits=ok).pages) == 3
    for limits in (ExtractLimits(max_chars=total - 1), ExtractLimits(max_bytes=len(data) - 1)):
        with pytest.raises(UnreadableDocument):
            extract_text(data, PDF, ocr=ocr, limits=limits)


def test_limits_apply_to_images():
    words = fake_words(WORDS)
    with pytest.raises(UnreadableDocument):
        extract_text(_png(), PNG, ocr=FakeOcr([words]), limits=ExtractLimits(max_chars=5))
    ocr = FakeOcr([])
    with pytest.raises(UnreadableDocument):
        extract_text(_png(), PNG, ocr=ocr, limits=ExtractLimits(max_bytes=5))
    assert not ocr.calls


@pytest.mark.parametrize("ocr", [None, FakeOcr([])], ids=["no-ocr", "ocr"])
def test_page_selection_keeps_original_numbers(ocr):
    doc = extract_text(_numbered(5), PDF, ocr=ocr, pages=range(2, 5))
    assert [p.number for p in doc.pages] == [2, 3, 4]
    assert all(f"Page number {p.number}." in p.text for p in doc.pages)
    doc = extract_text(_numbered(5), PDF, ocr=ocr, pages=[5, 1, 5])
    assert [p.number for p in doc.pages] == [1, 5]


def test_unselected_pages_are_not_read_by_ocr():
    ocr = FakeOcr([])
    scan = FPDF(unit="pt", format=(612, 792))
    scan.set_font("Helvetica", size=12)
    scan.add_page()
    scan.image(Image.new("L", (1600, 2000), 255), x=0, y=0, w=612, h=792)
    scan.add_page()
    scan.multi_cell(0, 16, WORDS)
    doc = extract_text(bytes(scan.output()), PDF, ocr=ocr, pages=[2])
    assert [p.number for p in doc.pages] == [2] and not ocr.calls


@pytest.mark.parametrize("pages", [[], [0], [4]], ids=["empty", "zero", "past-end"])
@pytest.mark.parametrize("ocr", [None, FakeOcr([])], ids=["no-ocr", "ocr"])
def test_a_selection_outside_the_document_is_an_error(pages, ocr):
    with pytest.raises(ValueError, match="page selection"):
        extract_text(_numbered(3), PDF, ocr=ocr, pages=pages)


def test_an_image_has_one_page():
    ocr = FakeOcr([fake_words(WORDS)])
    assert [p.number for p in extract_text(_png(), PNG, ocr=ocr, pages=[1]).pages] == [1]
    with pytest.raises(ValueError, match="page selection"):
        extract_text(_png(), PNG, ocr=ocr, pages=[2])


def test_selected_pages_without_text_still_need_ocr():
    with pytest.raises(NoTextLayer):
        extract_text(_pdf(WORDS, ""), PDF, pages=[2])


@pytest.mark.parametrize(
    ("text", "share", "mostly"),
    [
        ("", 0.0, False),
        ("123 (4) -- 5,000", 0.0, False),
        ("Invented rule", 0.0, False),
        ("बीमा पॉलिसी", 1.0, True),
        ("ab कख", 0.5, False),
        ("a कख 12.", 2 / 3, True),
    ],
)
def test_devanagari_share(text, share, mostly):
    assert devanagari_share(text) == pytest.approx(share)
    assert mostly_devanagari(text) is mostly
