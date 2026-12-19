"""Page-by-page extraction: the text layer where there is a usable one, else OCR.

Without an ``ocr`` engine only the text layer is read, and scans and images raise ``NoTextLayer``.
Nothing read by OCR is ever corrected (no spelling or model clean-up).
"""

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


def _text_layer(data: bytes, max_pages: int | None = None) -> list[str]:
    try:
        reader = PdfReader(BytesIO(data))
        if max_pages is not None and len(reader.pages) > max_pages:
            raise UnreadableDocument("the document has too many pages")
        return [tidy(page.extract_text() or "") for page in reader.pages]
    except (PyPdfError, ValueError, KeyError, OSError, RecursionError) as exc:
        raise UnreadableDocument("could not read the PDF") from exc


def _usable(text: str) -> bool:
    return len("".join(text.split())) >= MIN_PAGE_CHARS


def _extract_pdf(data: bytes, ocr: OcrEngine) -> ExtractedDocument:
    layers = _text_layer(data, MAX_PAGES)
    pages: list[PageText] = []
    with pdf.open_pdf(data) as document:
        if not layers or len(document) != len(layers):
            raise UnreadableDocument("could not read the PDF")
        for number, layer in enumerate(layers, 1):
            page = document[number - 1]
            image_side = pdf.covering_image(page)
            if image_side is None and _usable(layer):
                pages.append(PageText(number, layer))
                continue
            img = pdf.render(page)
            # a small picture stretched over a page is still a low-resolution scan
            short_side = min(img.size) if not image_side else min(*img.size, image_side)
            pages.append(_read_page(number, img, short_side, ocr))
    return ExtractedDocument(pages)


def extract_text(
    data: bytes, content_type: str, *, ocr: OcrEngine | None = None
) -> ExtractedDocument:
    """With ``ocr``, unreadable pages come back empty and marked; the caller decides the status.

    Raises ``UnreadableDocument`` (including ``OcrFailed``), ``NoTextLayer`` (only without
    ``ocr``), ``OcrTimeout`` or ``OcrUnavailable``.
    """
    ctype = content_type.split(";")[0].strip().lower()
    if ctype.startswith("image/"):
        if ocr is None:
            raise NoTextLayer("image documents have no text layer")
        img, short_side = images.load_image(data, ctype)
        return ExtractedDocument([_read_page(1, img, short_side, ocr)])
    if ctype != "application/pdf":
        raise UnreadableDocument("unsupported content type")
    if ocr is not None:
        return _extract_pdf(data, ocr)
    pages = [PageText(i, text) for i, text in enumerate(_text_layer(data), 1)]
    if not any(_usable(p.text) for p in pages):
        raise NoTextLayer("the PDF has no usable text layer")
    return ExtractedDocument(pages)
