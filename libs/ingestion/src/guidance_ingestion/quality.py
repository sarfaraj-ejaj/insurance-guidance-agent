"""Page quality (Slice 6, D4). Every threshold is a starting value, to be calibrated on the eval."""

import unicodedata

from guidance_domain import PageQuality
from PIL import Image, ImageChops, ImageFilter, ImageStat

from guidance_ingestion.ocr import Word

MIN_SHORT_SIDE = 1000
BLUR_MIN_SHARPNESS = 0.3  # strongest edges (Laplacian) as a share of the contrast
DARK_MEAN = 90.0
MIN_CONTRAST_RANGE = 80  # between the darkest and brightest 0.01%
MIN_CHARS = 20
UNREADABLE_CONFIDENCE = 40.0
POOR_CONFIDENCE = 75.0
LOW_WORD_CONFIDENCE = 60.0
MAX_LOW_WORD_SHARE = 0.3
MAX_OTHER_SCRIPT_SHARE = 0.3
SCRIPT_CHECK_CONFIDENCE = 60.0  # below this, ask the engine which script the page is in
MIN_SCRIPT_CONFIDENCE = 2.0
MAX_DEVANAGARI_SHARE = 0.5  # "mostly Devanagari": such a library page cannot be published

_LAPLACIAN = ImageFilter.Kernel((3, 3), [0, 1, 0, 1, -4, 1, 0, 1, 0], scale=1, offset=128)


def _percentile(histogram: list[int], fraction: float) -> int:
    target = sum(histogram) * fraction
    seen = 0
    for level, count in enumerate(histogram):
        seen += count
        if seen >= target:
            return level
    return 255


def image_reasons(img: Image.Image, short_side: int) -> list[str]:
    """Checks before OCR on a greyscale page. ``short_side`` is that of the source picture."""
    reasons = []
    if short_side < MIN_SHORT_SIDE:
        reasons.append("low_resolution")
    histogram = img.histogram()
    contrast = _percentile(histogram, 0.9999) - _percentile(histogram, 0.0001)
    if ImageStat.Stat(img).mean[0] < DARK_MEAN:
        reasons.append("dark")
    if contrast < MIN_CONTRAST_RANGE:
        reasons.append("low_contrast")
    small = img
    if img.width > 1000:
        small = img.resize((1000, max(1, img.height * 1000 // img.width)))
    if min(small.size) > 4 and contrast > 0:
        edges = small.filter(_LAPLACIAN).crop((2, 2, small.width - 2, small.height - 2))
        response = ImageChops.difference(edges, Image.new("L", edges.size, 128))
        # a high percentile, not the variance: a page with two lines of text is not "blurry"
        if _percentile(response.histogram(), 0.9999) / contrast < BLUR_MIN_SHARPNESS:
            reasons.append("blurry")
    return reasons


def mean_confidence(words: list[Word]) -> float | None:
    """Length-weighted mean word confidence."""
    scored = [(len(w.text), w.confidence) for w in words if w.confidence is not None]
    total = sum(n for n, _ in scored)
    return sum(n * c for n, c in scored) / total if total else None


def _other_script_share(words: list[Word]) -> float:
    letters = [c for w in words for c in w.text if unicodedata.category(c)[0] in "LM"]
    other = sum(not unicodedata.name(c, "").startswith("LATIN") for c in letters)
    return other / len(letters) if letters else 0.0


def devanagari_share(text: str) -> float:
    """Devanagari letters and marks as a share of all letters and marks; 0 if there are none."""
    letters = [c for c in text if unicodedata.category(c)[0] in "LM"]
    found = sum(unicodedata.name(c, "").startswith("DEVANAGARI") for c in letters)
    return found / len(letters) if letters else 0.0


def mostly_devanagari(text: str) -> bool:
    """Only sees what was extracted: a page OCR marked ``unsupported_script`` has no text."""
    return devanagari_share(text) > MAX_DEVANAGARI_SHARE


def judge(
    words: list[Word], reasons: list[str], *, script: tuple[str, float] | None = None
) -> tuple[PageQuality, list[str]]:
    """Combine the image reasons with what the reading shows."""
    reasons = list(reasons)
    if sum(len(w.text) for w in words) < MIN_CHARS:
        return PageQuality.unreadable, [*reasons, "no_text"]
    unreadable = False
    other = _other_script_share(words) > MAX_OTHER_SCRIPT_SHARE
    if script is not None and script[0] != "Latin" and script[1] >= MIN_SCRIPT_CONFIDENCE:
        other = True
    if other:
        reasons.append("unsupported_script")
        unreadable = True
    confidence = mean_confidence(words)
    if confidence is not None:
        low = sum(w.confidence is not None and w.confidence < LOW_WORD_CONFIDENCE for w in words)
        if confidence < UNREADABLE_CONFIDENCE:
            reasons.append("low_confidence")
            unreadable = True
        elif confidence < POOR_CONFIDENCE or low / len(words) > MAX_LOW_WORD_SHARE:
            reasons.append("low_confidence")
    if unreadable:
        return PageQuality.unreadable, reasons
    return (PageQuality.poor if reasons else PageQuality.good), reasons
