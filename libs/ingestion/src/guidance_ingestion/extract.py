"""Text-layer PDF extraction. Scans and images raise ``NoTextLayer`` (OCR is a later plug-in)."""

from dataclasses import dataclass
from io import BytesIO

from guidance_core.errors import GuidanceError
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from guidance_ingestion.text import is_heading, is_list_item

MIN_PAGE_CHARS = 20  # fewer non-space characters than this counts as "no text"


class NoTextLayer(GuidanceError):
    """The document has no usable text layer (scan or image): needs OCR or review."""

    code = "no_text_layer"
    status = 422


class UnreadableDocument(GuidanceError):
    code = "unreadable_document"
    status = 422


@dataclass(frozen=True)
class PageText:
    number: int  # 1-based
    text: str


@dataclass(frozen=True)
class ExtractedDocument:
    pages: list[PageText]


def _tidy(raw: str) -> str:
    """Normalise whitespace; keep line breaks only before headings and list items."""
    out: list[str] = []
    prev_heading = False
    for line in raw.replace("\r", "\n").split("\n"):
        line = " ".join(line.split())
        if not line:
            prev_heading = True  # a blank line separates paragraphs
            continue
        heading = is_heading(line)
        if not out or heading or prev_heading or is_list_item(line):
            out.append(line)
        else:
            out[-1] = f"{out[-1]} {line}"
        prev_heading = heading
    return "\n".join(out)


def extract_text(data: bytes, content_type: str) -> ExtractedDocument:
    ctype = content_type.split(";")[0].strip().lower()
    if ctype.startswith("image/"):
        raise NoTextLayer("image documents have no text layer")
    if ctype != "application/pdf":
        raise UnreadableDocument("unsupported content type")
    try:
        reader = PdfReader(BytesIO(data))
        pages = [
            PageText(i, _tidy(page.extract_text() or "")) for i, page in enumerate(reader.pages, 1)
        ]
    except (PyPdfError, ValueError, KeyError, OSError, RecursionError) as exc:
        raise UnreadableDocument("could not read the PDF") from exc
    if not pages or all(len("".join(p.text.split())) < MIN_PAGE_CHARS for p in pages):
        raise NoTextLayer("the PDF has no usable text layer")
    return ExtractedDocument(pages)
