"""PDFium: deciding whether a page is a scan, and rendering it. Runs on hostile input.

No forms, scripts or annotations are processed. PDFium is not thread-safe.
"""

from collections.abc import Iterator
from contextlib import contextmanager

import pypdfium2 as pdfium
from PIL import Image

from guidance_ingestion.errors import UnreadableDocument
from guidance_ingestion.images import fit_scale

RENDER_DPI = 300
IMAGE_COVERAGE = 0.8
MAX_OBJECTS = 5000
MAX_FORM_DEPTH = 4


@contextmanager
def open_pdf(data: bytes) -> Iterator[pdfium.PdfDocument]:
    try:
        document = pdfium.PdfDocument(data)
    except Exception:  # noqa: BLE001 - never let a parser message escape
        raise UnreadableDocument("could not read the PDF") from None
    try:
        yield document
    except pdfium.PdfiumError:
        raise UnreadableDocument("could not read the PDF") from None
    finally:
        document.close()


def covering_image(page: pdfium.PdfPage) -> int | None:
    """If one image covers most of the page: its short side in pixels. Else None.

    A page with more objects than we are willing to inspect counts as a scan (0): rendering it
    is safe, trusting its text layer is not.
    """
    left, bottom, right, top = page.get_bbox()
    area = (right - left) * (top - bottom)
    if area <= 0:
        return None
    for count, obj in enumerate(page.get_objects(max_depth=MAX_FORM_DEPTH)):
        if count >= MAX_OBJECTS:
            return 0
        if not isinstance(obj, pdfium.PdfImage):
            continue
        x0, y0, x1, y1 = obj.get_bounds()
        width = max(0.0, min(x1, right) - max(x0, left))
        height = max(0.0, min(y1, top) - max(y0, bottom))
        if width * height / area >= IMAGE_COVERAGE:
            return min(obj.get_px_size())
    return None


def render(page: pdfium.PdfPage) -> Image.Image:
    """Greyscale at about 300 DPI, smaller when the page is so large it would break the caps."""
    width, height = page.get_size()
    if not (width > 0 and height > 0):
        raise UnreadableDocument("a page has no size")
    scale = RENDER_DPI / 72
    # 0.999: PDFium rounds pixel sizes up
    scale *= min(1.0, fit_scale(width * scale, height * scale) * 0.999)
    if min(width, height) * scale < 1:
        raise UnreadableDocument("a page has an impossible shape")
    bitmap = page.render(
        scale=scale,  # pyright: ignore[reportArgumentType]
        grayscale=True,
        may_draw_forms=False,
        draw_annots=False,
    )
    return bitmap.to_pil().convert("L")
