import io
import re
import shutil
import subprocess

import pypdfium2 as pdfium
import pytest
from guidance_ingestion.scan_fakes import (
    HOSTILE_KINDS,
    SCAN_FORMATS,
    SCAN_VARIANTS,
    FakeScan,
    all_fake_scans,
    all_hostile_inputs,
    fake_scan,
    hostile_input,
)
from PIL import Image
from pypdf import PdfReader

_FIELDS = {
    "policy_number",
    "insured_name",
    "product_name",
    "policy_start_date",
    "policy_end_date",
    "sum_insured",
}
_MIME = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg"}
_PDF_ONLY = {"two_page", "full_policy", "mixed", "bad_text_layer", "injection"}


def _images(scan: FakeScan) -> list[Image.Image]:
    """Every page as grayscale pixels (PDF pages are rendered), for content comparison."""
    if scan.content_type != "application/pdf":
        with Image.open(io.BytesIO(scan.data)) as im:
            return [im.convert("L")]
    doc = pdfium.PdfDocument(scan.data)
    try:
        return [doc[i].render(scale=1).to_pil().convert("L") for i in range(len(doc))]
    finally:
        doc.close()


@pytest.mark.parametrize("variant", SCAN_VARIANTS)
def test_variant_shape_and_truth(variant: str) -> None:
    s = fake_scan(variant)
    assert s.variant == variant
    assert s.content_type in _MIME.values()
    assert 0 < len(s.data) < 10_000_000  # the upload limit
    assert [p.number for p in s.pages] == list(range(1, len(s.pages) + 1))
    assert len(_images(s)) == len(s.pages)
    for p in s.pages:
        assert p.source in ("ocr", "text_layer")
        assert p.allowed_quality and set(p.allowed_quality) <= {"good", "poor", "unreadable"}
        assert p.quality == p.allowed_quality[0]
    if variant != "unsupported_script":
        assert set(s.fields) == _FIELDS
        for name, f in s.fields.items():
            assert f.value in s.pages[f.page - 1].text, name
    else:
        assert not s.fields


@pytest.mark.parametrize("variant", SCAN_VARIANTS)
def test_deterministic_content(variant: str) -> None:
    a, b = fake_scan(variant, 1), fake_scan(variant, 1)
    assert (a.pages, a.fields) == (b.pages, b.fields)
    assert [i.tobytes() for i in _images(a)] == [i.tobytes() for i in _images(b)]


def test_seeds_differ() -> None:
    a, b = fake_scan("clean", 0), fake_scan("clean", 1)
    assert a.fields != b.fields
    assert a.data != b.data


@pytest.mark.parametrize("fmt", SCAN_FORMATS)
def test_formats(fmt: str) -> None:
    s = fake_scan("clean", fmt=fmt)
    assert s.content_type == _MIME[fmt]
    magic = {"pdf": b"%PDF-", "png": b"\x89PNG", "jpg": b"\xff\xd8\xff"}[fmt]
    assert s.data.startswith(magic)


def test_unknown_names_and_bad_format_rejected() -> None:
    with pytest.raises(ValueError):
        fake_scan("nope")
    with pytest.raises(ValueError):
        fake_scan("clean", fmt="tiff")
    with pytest.raises(ValueError):
        fake_scan("two_page", fmt="png")
    with pytest.raises(ValueError):
        hostile_input("nope")


def test_all_fake_scans_covers_every_variant_and_format() -> None:
    scans = all_fake_scans(seeds=(0,))
    assert {s.variant for s in scans} == set(SCAN_VARIANTS)
    assert {s.content_type for s in scans} == set(_MIME.values())
    assert all(s.content_type == "application/pdf" for s in scans if s.variant in _PDF_ONLY)


def test_scanned_pdf_has_no_text_layer_but_mixed_and_bad_layer_do() -> None:
    def layer(s: FakeScan) -> list[str]:
        return [p.extract_text().strip() for p in PdfReader(io.BytesIO(s.data)).pages]

    assert layer(fake_scan("clean", fmt="pdf")) == [""]
    mixed = fake_scan("mixed")
    assert [p.source for p in mixed.pages] == ["ocr", "text_layer"]
    scanned, typed = layer(mixed)
    assert scanned == "" and len(typed) > 100

    bad = fake_scan("bad_text_layer")
    (hidden,) = layer(bad)
    assert bad.pages[0].source == "ocr"
    assert set(bad.decoys) == {"policy_number", "sum_insured"}
    for name, wrong in bad.decoys.items():
        assert wrong in hidden and wrong != bad.fields[name].value
        assert wrong not in bad.pages[0].text


def test_rupee_and_lakh_grouping() -> None:
    for seed in range(4):
        value = fake_scan("rupee_lakh", seed).fields["sum_insured"].value
        assert re.fullmatch(r"₹\d{1,2},\d\d,\d{3}", value)


def test_look_alike_digits() -> None:
    f = fake_scan("look_alike_digits").fields
    assert re.fullmatch(r"FAKE-[015678]{4}", f["policy_number"].value)
    assert not set(re.sub(r"\D", "", f["sum_insured"].value)) - set("015678")


def test_values_are_fake() -> None:
    for s in all_fake_scans(seeds=(0, 1)):
        if s.fields:
            assert s.fields["policy_number"].value.startswith("FAKE-")
            text = " ".join(p.text for p in s.pages)
            assert "fake" in text.lower()
            for phone in re.findall(r"\d{3} \d{4} \d{4}", text):
                assert phone.startswith("000")


def test_injection_and_quality_expectations() -> None:
    inj = fake_scan("injection")
    assert inj.injection_text and inj.injection_text in " ".join(p.text for p in inj.pages)
    assert fake_scan("clean").pages[0].allowed_quality == ("good",)
    assert fake_scan("unreadable").pages[0].allowed_quality == ("unreadable",)
    assert fake_scan("unsupported_script").expected_reasons == ("unsupported_script",)


def test_degradations_change_pixels_and_size() -> None:
    clean = _images(fake_scan("clean", fmt="png"))[0]
    assert min(clean.size) >= 1000
    low = _images(fake_scan("low_resolution", fmt="png"))[0]
    assert min(low.size) < 1000
    faint = _images(fake_scan("low_contrast", fmt="png"))[0]
    lo, hi = faint.getextrema()
    assert hi - lo < 100  # type: ignore[operator]


def test_hostile_inputs() -> None:
    items = all_hostile_inputs()
    assert [i.kind for i in items] == list(HOSTILE_KINDS)
    for i in items:
        assert 0 < len(i.data) < 10_000_000  # small enough to pass the byte limit
    by = {i.kind: i for i in items}

    for kind in ("huge_dimensions_png", "pixel_bomb_png"):
        data = by[kind].data
        w, h = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        assert w * h > 50_000_000

    for kind in ("truncated_jpeg", "corrupt_png"):
        with (
            pytest.raises((OSError, SyntaxError, ValueError)),
            Image.open(io.BytesIO(by[kind].data)) as im,
        ):
            im.load()

    with pytest.raises(Exception):  # noqa: B017 - any parser error
        len(PdfReader(io.BytesIO(by["corrupt_pdf"].data)).pages)

    box = PdfReader(io.BytesIO(by["giant_mediabox_pdf"].data)).pages[0].mediabox
    assert float(box.width) >= 14_000
    assert hostile_input("corrupt_pdf") == by["corrupt_pdf"]


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="needs the tesseract binary")
@pytest.mark.parametrize("seed", [0, 1])
@pytest.mark.parametrize(
    "variant", ["clean", "skewed", "noisy", "shadow", "jpeg_artifacts", "typical_photo"]
)
def test_mild_variants_stay_machine_readable(variant: str, seed: int) -> None:
    s = fake_scan(variant, seed, fmt="png")
    out = subprocess.run(  # noqa: S603
        ["tesseract", "stdin", "stdout", "-l", "eng", "--psm", "3"],  # noqa: S607
        input=s.data,
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout.decode()
    for name in ("policy_number", "insured_name", "policy_start_date", "sum_insured"):
        assert s.fields[name].value in out, name
