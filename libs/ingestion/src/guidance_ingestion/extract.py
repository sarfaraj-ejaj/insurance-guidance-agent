"""Page-by-page extraction: the text layer where there is a usable one, else OCR.

Without an ``ocr`` engine only the text layer is read, and scans and images raise ``NoTextLayer``.
Nothing read by OCR is ever corrected (no spelling or model clean-up).

Exceeding a limit refuses the document; text is never cut.
"""

from collections.abc import Collection
from dataclasses import dataclass, replace
from io import BytesIO

from guidance_domain import PageQuality, TextSource
from PIL import Image
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from guidance_ingestion import images, pdf, quality
from guidance_ingestion.errors import NoTextLayer, UnreadableDocument
from guidance_ingestion.ocr import PAGE_TIMEOUT_S, OcrEngine, Word
from guidance_ingestion.text import tidy

MIN_PAGE_CHARS = 20  # fewer non-space characters than this counts as "no text"
MAX_PAGES = 40  # same as the upload limit; applies when OCR is on
LANG = "eng"


@dataclass(frozen=True)
class ExtractLimits:
    """Caller's limits. None means no limit. ``max_pages`` counts the whole file."""

    max_bytes: int | None = None
    max_pages: int | None = None
    max_chars: int | None = None


# Library jobs only (Slice 9, D8). User uploads pass no limits and keep the defaults.
LIBRARY_LIMITS = ExtractLimits(max_bytes=100 * 1024 * 1024, max_pages=300, max_chars=2_000_000)


@dataclass(frozen=True)
class PageText:
    number: int  # 1-based
    text: str  # empty for an unreadable page
    source: TextSource = TextSource.text_layer
    quality: PageQuality = PageQuality.good
    confidence: float | None = None  # 0..100, OCR pages only
    reasons: tuple[str, ...] = ()
    words: tuple[Word, ...] = ()  # OCR pages only


@dataclass(frozen=True)
class ExtractedDocument:
    pages: list[PageText]


def _assemble(words: list[Word], width: int, height: int) -> tuple[str, tuple[Word, ...]]:
    """The page text, through the same tidying as a text layer, and each word's place in it."""
    cleaned = [(w, " ".join(w.text.split())) for w in words]
    cleaned = [(w, t) for w, t in cleaned if t]
    raw = ""
    previous: Word | None = None
    for word, text in cleaned:
        if previous is not None:
            if word.paragraph != previous.paragraph:
                raw += "\n\n"
            elif word.line != previous.line:
                raw += "\n"
            else:
                raw += " "
        raw += text
        previous = word
    page_text = tidy(raw)
    placed: list[Word] = []
    cursor = 0
    for word, text in cleaned:  # tidying only changes the whitespace between words
        start = page_text.index(text, cursor)
        cursor = start + len(text)
        x0, y0, x1, y1 = word.bbox
        box = (_unit(x0 / width), _unit(y0 / height), _unit(x1 / width), _unit(y1 / height))
        placed.append(replace(word, text=text, bbox=box, start=start, end=cursor))
    return page_text, tuple(placed)


def _unit(value: float) -> float:
    return min(1.0, max(0.0, value))


def _read_page(number: int, img: Image.Image, short_side: int, ocr: OcrEngine) -> PageText:
    reasons = quality.image_reasons(img, short_side)
    png = images.to_png(img)
    words = ocr.read(png, lang=LANG, timeout_s=PAGE_TIMEOUT_S)
    confidence = quality.mean_confidence(words)
    script = None
    detect = getattr(ocr, "detect_script", None)
    if detect and confidence is not None and confidence < quality.SCRIPT_CHECK_CONFIDENCE:
        script = detect(png, timeout_s=PAGE_TIMEOUT_S)
    verdict, reasons = quality.judge(words, reasons, script=script)
    text, placed = "", ()
    if verdict is not PageQuality.unreadable:
        text, placed = _assemble(words, img.width, img.height)
    return PageText(number, text, TextSource.ocr, verdict, confidence, tuple(reasons), placed)


def _select(pages: Collection[int] | None, total: int) -> list[int]:
    """The 1-based page numbers to read, in document order."""
    if pages is None:
        return list(range(1, total + 1))
    chosen = sorted(set(pages))
    if not chosen or chosen[0] < 1 or chosen[-1] > total:
        raise ValueError("the page selection is empty or outside the document")
    return chosen


def _check_chars(count: int, limits: ExtractLimits) -> None:
    if limits.max_chars is not None and count > limits.max_chars:
        raise UnreadableDocument("the document has too much text")


def _text_layer(
    data: bytes, limits: ExtractLimits, pages: Collection[int] | None
) -> tuple[int, dict[int, str]]:
    """The page count of the file, and the text layer of each selected page."""
    try:
        reader = PdfReader(BytesIO(data))
        total = len(reader.pages)
        if limits.max_pages is not None and total > limits.max_pages:
            raise UnreadableDocument("the document has too many pages")
    except (PyPdfError, ValueError, KeyError, OSError, RecursionError) as exc:
        raise UnreadableDocument("could not read the PDF") from exc
    numbers = _select(pages, total)
    try:
        return total, {n: tidy(reader.pages[n - 1].extract_text() or "") for n in numbers}
    except (PyPdfError, ValueError, KeyError, OSError, RecursionError) as exc:
        raise UnreadableDocument("could not read the PDF") from exc


def _usable(text: str) -> bool:
    return len("".join(text.split())) >= MIN_PAGE_CHARS


def _extract_pdf(
    data: bytes, ocr: OcrEngine, limits: ExtractLimits, selection: Collection[int] | None
) -> ExtractedDocument:
    total, layers = _text_layer(data, limits, selection)
    pages: list[PageText] = []
    chars = 0
    with pdf.open_pdf(data) as document:
        if not total or len(document) != total:
            raise UnreadableDocument("could not read the PDF")
        for number, layer in layers.items():
            page = document[number - 1]
            image_side = pdf.covering_image(page)
            if image_side is None and _usable(layer):
                pages.append(PageText(number, layer))
            else:
                img = pdf.render(page)
                # a small picture stretched over a page is still a low-resolution scan
                short_side = min(img.size) if not image_side else min(*img.size, image_side)
                pages.append(_read_page(number, img, short_side, ocr))
            chars += len(pages[-1].text)
            _check_chars(chars, limits)
    return ExtractedDocument(pages)


def extract_text(
    data: bytes,
    content_type: str,
    *,
    ocr: OcrEngine | None = None,
    limits: ExtractLimits | None = None,
    pages: Collection[int] | None = None,
) -> ExtractedDocument:
    """With ``ocr``, unreadable pages come back empty and marked; the caller decides the status.

    Without ``limits``, only the ``MAX_PAGES`` cap with OCR applies. ``pages`` picks 1-based page
    numbers (kept in the result); other pages are not read. An image is page 1.

    Raises ``UnreadableDocument`` (including ``OcrFailed``), ``NoTextLayer`` (only without
    ``ocr``), ``OcrTimeout``, ``OcrUnavailable``, or ``ValueError`` for a bad page selection.
    """
    if limits is None:
        limits = ExtractLimits(max_pages=MAX_PAGES if ocr is not None else None)
    if limits.max_bytes is not None and len(data) > limits.max_bytes:
        raise UnreadableDocument("the document is too large")
    ctype = content_type.split(";")[0].strip().lower()
    if ctype.startswith("image/"):
        if ocr is None:
            raise NoTextLayer("image documents have no text layer")
        _select(pages, 1)
        img, short_side = images.load_image(data, ctype)
        page = _read_page(1, img, short_side, ocr)
        _check_chars(len(page.text), limits)
        return ExtractedDocument([page])
    if ctype != "application/pdf":
        raise UnreadableDocument("unsupported content type")
    if ocr is not None:
        return _extract_pdf(data, ocr, limits, pages)
    _, layers = _text_layer(data, limits, pages)
    _check_chars(sum(map(len, layers.values())), limits)
    if not any(_usable(text) for text in layers.values()):
        raise NoTextLayer("the PDF has no usable text layer")
    return ExtractedDocument([PageText(n, text) for n, text in layers.items()])
