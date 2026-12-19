"""Decoding of untrusted PNG/JPEG and normalisation for OCR (Pillow only)."""

import contextlib
import math
import warnings
from io import BytesIO

from PIL import Image, ImageOps

from guidance_ingestion.errors import UnreadableDocument

MAX_IMAGE_PIXELS = 50_000_000  # same as the upload limit; checked before any pixel is decoded
MAX_RENDER_PIXELS = 12_000_000
MAX_LONG_SIDE = 4000
_FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG"}

Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


def fit_scale(width: float, height: float) -> float:
    """The factor (<= 1) that brings a picture within the OCR size limits."""
    return min(
        1.0, MAX_LONG_SIDE / max(width, height), math.sqrt(MAX_RENDER_PIXELS / (width * height))
    )


def load_image(data: bytes, content_type: str) -> tuple[Image.Image, int]:
    """An upright greyscale image within the limits, and the short side of the original."""
    fmt = _FORMATS.get(content_type)
    if fmt is None:
        raise UnreadableDocument("unsupported content type")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(BytesIO(data), formats=[fmt])
            width, height = img.size
            if width * height > MAX_IMAGE_PIXELS:
                raise UnreadableDocument("the image is too large")
            scale = fit_scale(width, height)
            if fmt == "JPEG" and scale < 1:  # decode smaller, saving memory
                img.draft("L", (int(width * scale), int(height * scale)))
            img.load()
        with contextlib.suppress(Exception):  # damaged metadata is not a damaged picture
            img = ImageOps.exif_transpose(img)
        if "A" in img.getbands() or "transparency" in img.info:
            rgba = img.convert("RGBA")
            img = Image.alpha_composite(Image.new("RGBA", rgba.size, "white"), rgba)
        img = img.convert("L")
        scale = fit_scale(*img.size)
        if scale < 1:
            size = (max(1, int(img.width * scale)), max(1, int(img.height * scale)))
            img = img.resize(size, Image.Resampling.LANCZOS)
    except UnreadableDocument:
        raise
    except Exception:  # noqa: BLE001 - never let a decoder message escape
        raise UnreadableDocument("could not read the image") from None
    return img, min(width, height)


def to_png(img: Image.Image) -> bytes:
    buf = BytesIO()
    img.save(buf, "PNG", compress_level=1)
    return buf.getvalue()
