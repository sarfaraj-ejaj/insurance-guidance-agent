"""Fake SCANNED policies with KNOWN ground truth, for Slice 6 tests and evals.

Pages of the fake claim policies (``claim_fakes``) are drawn to images with DejaVu and degraded
with seeded operations only. Deterministic for a given Pillow and DejaVu version; compare pixels,
not PDF bytes. Needs the ``fpdf2`` extra and the ``fonts-dejavu-core`` system package.

The expected qualities are the author's intent, not a calibrated measurement: ``quality`` is the
expected page quality and ``allowed_quality`` lists what an honest detector may also say.
Simulated scans are cleaner than real ones: a regression guard, not an accuracy claim.
"""

import io
import random
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import cache

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from guidance_ingestion.claim_fakes import ClaimPolicy, claim_policy
from guidance_ingestion.coverage_fakes import indian_grouping
from guidance_ingestion.testing import _fmt_date  # pyright: ignore[reportPrivateUsage]

SCAN_FORMATS: tuple[str, ...] = ("pdf", "png", "jpg")
_CONTENT_TYPES = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg"}
_FONT_DIR = "/usr/share/fonts/truetype/dejavu"
_PAGE = (1240, 1754)  # A4 at 150 DPI
_DPI = 150
_MARGIN = 100
_EPOCH = datetime(2030, 1, 1, tzinfo=UTC)  # fixed PDF creation date
_DECOY_NUMBER = "FAKE-0000"
_DECOY_SUM = "Rs. 99,99,999"


@dataclass(frozen=True)
class FieldTruth:
    value: str  # exactly as drawn on the page
    page: int  # 1-based


@dataclass(frozen=True)
class PageTruth:
    number: int  # 1-based
    text: str  # what is drawn (paragraphs joined by newlines, before wrapping)
    source: str  # "ocr" | "text_layer"
    allowed_quality: tuple[str, ...]  # "good" | "poor" | "unreadable"; the first is expected

    @property
    def quality(self) -> str:
        return self.allowed_quality[0]


@dataclass(frozen=True)
class FakeScan:
    variant: str
    seed: int
    data: bytes
    content_type: str
    fields: dict[str, FieldTruth]  # keyed by FIELD_NAMES; empty for unsupported_script
    pages: list[PageTruth]
    expected_reasons: tuple[str, ...] = ()  # quality reason codes the variant is meant to trigger
    decoys: dict[str, str] = field(default_factory=dict[str, str])  # wrong hidden text-layer values
    injection_text: str | None = None


@dataclass(frozen=True)
class HostileInput:
    kind: str
    data: bytes
    content_type: str


# --- drawing ---------------------------------------------------------------------------------


@cache
def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    path = f"{_FONT_DIR}/DejaVuSans{'-Bold' if bold else ''}.ttf"
    try:
        return ImageFont.truetype(path, size)
    except OSError as exc:
        raise RuntimeError(f"scan fakes need fonts-dejavu-core: {path} is missing") from exc


def _wrap(text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    lines: list[str] = []
    for word in text.split():
        joined = f"{lines[-1]} {word}" if lines else word
        if lines and font.getlength(joined) <= width:
            lines[-1] = joined
        else:
            lines.append(word)
    return lines


def _is_heading(line: str) -> bool:
    return line == "FAKE POLICY SCHEDULE" or (
        line[:1].isdigit() and line[1:3] == ". " and not line.endswith(".")
    )


def _draw_page(text: str, *, two_column: bool = False) -> Image.Image:
    img = Image.new("L", _PAGE, 255)
    draw = ImageDraw.Draw(img)
    width = _PAGE[0] - 2 * _MARGIN
    y = _MARGIN
    for line in text.split("\n"):
        label, sep, value = line.partition(": ")
        if two_column and sep and label != "Insurer":
            row = 48
            for x0, x1, cell in ((_MARGIN, 500, label), (500, _PAGE[0] - _MARGIN, value)):
                draw.rectangle((x0, y, x1, y + row), outline=0, width=2)
                draw.text((x0 + 14, y + 10), cell, font=_font(24), fill=0)
            y += row
            continue
        heading = _is_heading(line)
        font = _font(30, bold=True) if heading else _font(24)
        y += 14 if heading else 0
        for part in _wrap(line, font, width):
            draw.text((_MARGIN, y), part, font=font, fill=0)
            y += 40 if heading else 34
        y += 14
    if y > _PAGE[1] - 20:
        raise ValueError("fake page text does not fit on one page")
    return img


# --- degradations (seeded only) --------------------------------------------------------------

Degrade = Callable[[Image.Image, random.Random], Image.Image]


def _rotate(img: Image.Image, rng: random.Random) -> Image.Image:
    turn = rng.choice(
        [Image.Transpose.ROTATE_90, Image.Transpose.ROTATE_180, Image.Transpose.ROTATE_270]
    )
    return img.transpose(turn)


def _skew(img: Image.Image, rng: random.Random, low: float = 2.0, high: float = 4.0) -> Image.Image:
    angle = rng.choice([-1, 1]) * rng.uniform(low, high)
    return img.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255)


def _perspective(img: Image.Image, rng: random.Random, amount: int) -> Image.Image:
    w, h = img.size

    def out() -> int:  # outwards only, so no text is cut off
        return rng.randrange(amount // 3, amount)

    quad = (-out(), -out(), -out(), h + out(), w + out(), h + out(), w + out(), -out())
    return img.transform(
        img.size, Image.Transform.QUAD, quad, Image.Resampling.BICUBIC, fillcolor=200
    )


def _noise(img: Image.Image, rng: random.Random, amplitude: float) -> Image.Image:
    raw = Image.frombytes("L", img.size, rng.randbytes(img.width * img.height))
    centred = raw.point([round(128 + (v - 128) / 128 * amplitude) for v in range(256)])
    return ImageChops.add(img, centred, 1.0, -128)


def _blur(img: Image.Image, radius: float) -> Image.Image:
    return img.filter(ImageFilter.GaussianBlur(radius))


def _scale(img: Image.Image, factor: float) -> Image.Image:
    size = (round(img.width * factor), round(img.height * factor))
    return img.resize(size, Image.Resampling.BILINEAR)


def _shadow(img: Image.Image, rng: random.Random, darkest: int = 175) -> Image.Image:
    ramp = Image.linear_gradient("L").point(
        [round(darkest + (255 - darkest) * v / 255) for v in range(256)]
    )
    turn = rng.choice([Image.Transpose.ROTATE_90, Image.Transpose.ROTATE_270])
    return ImageChops.multiply(img, ramp.transpose(turn).resize(img.size))


def _jpeg_pass(img: Image.Image, quality: int) -> Image.Image:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    with Image.open(buf) as out:
        return out.convert("L")


def _typical_photo(img: Image.Image, rng: random.Random) -> Image.Image:
    img = _perspective(_skew(img, rng, 0.5, 1.5), rng, 30)
    return _jpeg_pass(_noise(_shadow(img, rng, 185), rng, 14), 75)


def _bad_photo(img: Image.Image, rng: random.Random) -> Image.Image:
    img = _perspective(_skew(img, rng, 3, 6), rng, 90)
    img = _blur(_shadow(img, rng, 90), 1.8)
    return _jpeg_pass(_noise(_scale(img, 0.7), rng, 30), 30)


def _unreadable(img: Image.Image, rng: random.Random) -> Image.Image:
    return _noise(_blur(_scale(img, 0.25), 3.0), rng, 60)


def _low_contrast(img: Image.Image, rng: random.Random) -> Image.Image:
    return ImageEnhance.Contrast(img).enhance(0.22).point([min(255, v + 10) for v in range(256)])


# --- variants --------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Variant:
    degrade: Degrade | None = None
    quality: tuple[str, ...] = ("good",)
    reasons: tuple[str, ...] = ()
    fmt: str = "png"
    pdf_only: bool = False


_GOOD_OR_POOR = ("good", "poor")

_VARIANTS: dict[str, _Variant] = {
    "clean": _Variant(),
    "rotated": _Variant(_rotate),
    "skewed": _Variant(_skew),
    "noisy": _Variant(lambda i, r: _noise(i, r, 45), _GOOD_OR_POOR, fmt="jpg"),
    "blurred": _Variant(lambda i, r: _blur(i, 2.2), ("poor", "unreadable"), ("blurry",)),
    "low_resolution": _Variant(
        lambda i, r: _scale(i, 0.65), ("poor", "unreadable"), ("low_resolution",)
    ),
    "low_contrast": _Variant(_low_contrast, ("poor", "unreadable"), ("low_contrast",)),
    "shadow": _Variant(_shadow, _GOOD_OR_POOR, fmt="jpg"),
    "jpeg_artifacts": _Variant(lambda i, r: _jpeg_pass(i, 12), _GOOD_OR_POOR, fmt="jpg"),
    "typical_photo": _Variant(_typical_photo, _GOOD_OR_POOR, fmt="jpg"),
    "bad_photo": _Variant(_bad_photo, ("poor", "unreadable"), fmt="jpg"),
    "unreadable": _Variant(_unreadable, ("unreadable",), fmt="jpg"),
    "rupee_lakh": _Variant(),
    "look_alike_digits": _Variant(),
    "two_column": _Variant(),
    "unsupported_script": _Variant(None, ("unreadable",), ("unsupported_script",)),
    "two_page": _Variant(fmt="pdf", pdf_only=True),
    "full_policy": _Variant(fmt="pdf", pdf_only=True),
    "mixed": _Variant(fmt="pdf", pdf_only=True),
    "bad_text_layer": _Variant(fmt="pdf", pdf_only=True),
    "injection": _Variant(fmt="pdf", pdf_only=True),
}
SCAN_VARIANTS: tuple[str, ...] = tuple(_VARIANTS)


def _digits(rng: random.Random, n: int, pool: str = "015678") -> str:
    return "".join(rng.choice(pool) for _ in range(n))


def _replacements(variant: str, policy: ClaimPolicy, rng: random.Random) -> dict[str, str]:
    """Schedule values this variant draws instead of the claim policy's own."""
    if variant == "rupee_lakh":
        amount = rng.choice([500000, 750000, 1000000, 1500000, 2500000])
        return {"sum_insured": f"₹{indian_grouping(amount)}"}
    if variant != "look_alike_digits":
        return {}
    day, month = rng.choice([1, 5, 6, 7, 8, 15, 16, 17, 18]), rng.choice([1, 5, 6, 7, 8])
    start = date(2031, month, day)
    return {
        "policy_number": f"FAKE-{_digits(rng, 4)}",
        "sum_insured": f"Rs. {rng.choice('1578')},{_digits(rng, 2)},{_digits(rng, 3)}",
        "policy_start_date": _fmt_date(start, 0),
        "policy_end_date": _fmt_date(start + timedelta(days=364), 0),
    }


def _source_policy(variant: str, seed: int) -> ClaimPolicy:
    return claim_policy("injection" if variant == "injection" else "standard", seed)


def _unsupported_page(rng: random.Random) -> str:
    """Invented words in Armenian letters (DejaVu has no Devanagari for a Hindi page)."""
    letters = [chr(c) for c in range(0x561, 0x587)]

    def word() -> str:
        return "".join(rng.choice(letters) for _ in range(rng.randrange(3, 9)))

    return "\n".join(" ".join(word() for _ in range(9)) for _ in range(14))


def _encode(img: Image.Image, fmt: str) -> bytes:
    buf = io.BytesIO()
    if fmt == "png":
        img.save(buf, "PNG")
    else:
        img.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def _pdf(pages: list[Image.Image | str], hidden: str | None = None) -> bytes:
    """Image pages fill the page; ``str`` pages get a real text layer."""
    from fpdf import FPDF  # imported lazily: only the testing helpers need it
    from fpdf.enums import TextMode

    pdf = FPDF(unit="pt")
    pdf.set_creation_date(_EPOCH)
    pdf.set_auto_page_break(auto=False)
    for page in pages:
        if isinstance(page, str):
            pdf.add_page(format="A4")
            pdf.set_font("Helvetica", size=11)
            for line in page.split("\n"):
                pdf.multi_cell(0, 16, line, new_x="LMARGIN", new_y="NEXT")
            continue
        w, h = page.width * 72 / _DPI, page.height * 72 / _DPI
        pdf.add_page(orientation="L" if w > h else "P", format=(min(w, h), max(w, h)))
        pdf.image(io.BytesIO(_encode(page, "jpg")), x=0, y=0, w=w, h=h)
        if hidden:
            pdf.set_font("Helvetica", size=11)
            pdf.text_mode = TextMode.INVISIBLE
            for i, line in enumerate(hidden.split("\n")):
                pdf.text(50, 60 + 18 * i, line)
            pdf.text_mode = TextMode.FILL
    return bytes(pdf.output())


def fake_scan(variant: str, seed: int = 0, fmt: str | None = None) -> FakeScan:
    """A deterministic fake scanned policy. ``fmt`` defaults to the variant's usual format."""
    spec = _VARIANTS.get(variant)
    if spec is None:
        raise ValueError(f"unknown scan variant: {variant!r}")
    fmt = fmt or spec.fmt
    if fmt not in SCAN_FORMATS or (spec.pdf_only and fmt != "pdf"):
        raise ValueError(f"unsupported format {fmt!r} for scan variant {variant!r}")
    rng = random.Random(f"scans:{variant}:{seed}")  # noqa: S311 - fake data

    truth: dict[str, str] = {}
    injection: str | None = None
    if variant == "unsupported_script":
        texts = [_unsupported_page(rng)]
    else:
        policy = _source_policy(variant, seed)
        truth = dict(policy.truth)
        texts = list(policy.pages)
        for name, new in _replacements(variant, policy, rng).items():
            texts[0] = texts[0].replace(truth[name], new)
            truth[name] = new
        injection = policy.injection_text
        keep = {"two_page": 2, "mixed": 2, "injection": 2, "full_policy": len(texts)}
        texts = texts[: keep.get(variant, 1)]

    pages: list[PageTruth] = []
    drawn: list[Image.Image | str] = []
    for number, text in enumerate(texts, 1):
        if variant == "mixed" and number == 2:
            drawn.append(text)
            pages.append(PageTruth(number, text, "text_layer", ("good",)))
            continue
        img = _draw_page(text, two_column=variant == "two_column")
        drawn.append(spec.degrade(img, rng) if spec.degrade else img)
        shown = text.replace(": ", " ") if variant == "two_column" else text
        pages.append(PageTruth(number, shown, "ocr", spec.quality))

    decoys: dict[str, str] = {}
    hidden: str | None = None
    if variant == "bad_text_layer":
        decoys = {"policy_number": _DECOY_NUMBER, "sum_insured": _DECOY_SUM}
        hidden = texts[0]
        for name, wrong in decoys.items():
            hidden = hidden.replace(truth[name], wrong)

    if fmt == "pdf":
        data = _pdf(drawn, hidden)
    else:
        (only,) = drawn
        assert isinstance(only, Image.Image)
        data = _encode(only, fmt)

    return FakeScan(
        variant,
        seed,
        data,
        _CONTENT_TYPES[fmt],
        {name: FieldTruth(value, 1) for name, value in truth.items()},
        pages,
        spec.reasons,
        decoys,
        injection,
    )


def all_fake_scans(seeds: tuple[int, ...] = (0, 1)) -> list[FakeScan]:
    """Every variant for every seed; ``clean`` also in the two non-default formats."""
    out = [fake_scan(v, s) for v in SCAN_VARIANTS for s in seeds]
    out += [fake_scan("clean", s, f) for f in ("pdf", "jpg") for s in seeds]
    return out


# --- hostile inputs --------------------------------------------------------------------------


def _png(width: int, height: int, idat: bytes) -> bytes:
    """A minimal 1-bit grayscale PNG with whatever dimensions the header claims."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = struct.pack(">I", zlib.crc32(kind + body))
        return struct.pack(">I", len(body)) + kind + body + crc

    header = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    )


def _pixel_bomb() -> bytes:
    """A VALID PNG of 100 million pixels that is only a few kilobytes on disk."""
    side = 10_000
    return _png(side, side, zlib.compress(bytes((side // 8 + 1) * side), 9))


def _truncated_jpeg() -> bytes:
    data = _encode(_draw_page("This is a fake truncated document."), "jpg")
    return data[: len(data) // 3]


def _giant_mediabox() -> bytes:
    from fpdf import FPDF

    pdf = FPDF(unit="pt", format=(14_400, 14_400))
    pdf.set_creation_date(_EPOCH)
    pdf.add_page()
    pdf.image(io.BytesIO(_encode(Image.new("L", (64, 64), 0), "png")), 0, 0, 14_400, 14_400)
    return bytes(pdf.output())


_HOSTILE: dict[str, tuple[Callable[[], bytes], str]] = {
    "huge_dimensions_png": (lambda: _png(60_000, 60_000, zlib.compress(b"\0")), "png"),
    "pixel_bomb_png": (_pixel_bomb, "png"),
    "corrupt_png": (lambda: b"\x89PNG\r\n\x1a\n" + b"fake garbage " * 20, "png"),
    "truncated_jpeg": (_truncated_jpeg, "jpg"),
    "corrupt_pdf": (lambda: b"%PDF-1.7\n" + b"fake garbage " * 50, "pdf"),
    "giant_mediabox_pdf": (_giant_mediabox, "pdf"),
}
HOSTILE_KINDS: tuple[str, ...] = tuple(_HOSTILE)


def hostile_input(kind: str) -> HostileInput:
    """A hostile or broken upload. Each must end in a terminal status within the budget."""
    if kind not in _HOSTILE:
        raise ValueError(f"unknown hostile kind: {kind!r}")
    build, fmt = _HOSTILE[kind]
    return HostileInput(kind, build(), _CONTENT_TYPES[fmt])


def all_hostile_inputs() -> list[HostileInput]:
    return [hostile_input(k) for k in HOSTILE_KINDS]
