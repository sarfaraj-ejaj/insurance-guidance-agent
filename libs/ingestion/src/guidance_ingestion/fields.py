"""Field extraction with a model, then verification in code.

The model proposes ``{name: {value, page, quote}}``. A field is kept only if the quote occurs
verbatim (whitespace-normalised, case-insensitive) on the stated page and the value occurs inside
the quote. Everything else becomes ``None``. Nothing here logs document text, values or quotes.
"""

import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from guidance_domain import TextSource
from guidance_llm import Message, ModelGateway, Task

from guidance_ingestion.extract import ExtractedDocument, PageText
from guidance_ingestion.text import normalize

log = logging.getLogger(__name__)

FIELD_NAMES: tuple[str, ...] = (
    "policy_number",
    "insured_name",
    "product_name",
    "policy_start_date",
    "policy_end_date",
    "sum_insured",
)

_DESCRIPTIONS = {
    "policy_number": "the policy number / policy no.",
    "insured_name": "the name of the insured person or policyholder",
    "product_name": "the name of the insurance product or plan",
    "policy_start_date": "the policy start / inception date, exactly as written",
    "policy_end_date": "the policy end / expiry date, exactly as written",
    "sum_insured": "the sum insured amount, exactly as written (with currency symbol if shown)",
}

DEFAULT_MAX_CHARS = 12000
DEFAULT_MAX_PAGES = 3


@dataclass(frozen=True)
class FieldResult:
    name: str
    value: str | None
    page: int | None
    quote: str | None
    read_by: TextSource = TextSource.text_layer
    confidence: float | None = None  # OCR only: the lowest word confidence in the value
    bbox: tuple[float, float, float, float] | None = None  # OCR only: fractions of the page


def _none(name: str) -> FieldResult:
    return FieldResult(name, None, None, None)


def _schema() -> dict[str, Any]:
    item = {
        "type": "object",
        "properties": {
            "value": {"type": ["string", "null"]},
            "page": {"type": ["integer", "null"]},
            "quote": {"type": ["string", "null"]},
        },
        "required": ["value", "page", "quote"],
    }
    return {
        "type": "object",
        "properties": dict.fromkeys(FIELD_NAMES, item),
        "required": list(FIELD_NAMES),
    }


def _prompt(doc: ExtractedDocument, max_pages: int, max_chars: int) -> list[Message]:
    parts: list[str] = []
    used = 0
    for page in doc.pages[:max_pages]:
        room = max_chars - used
        if room <= 0:
            break
        body = page.text[:room]
        used += len(body)
        parts.append(f"[page {page.number}]\n{body}")
    fields = "\n".join(f"- {n}: {_DESCRIPTIONS[n]}" for n in FIELD_NAMES)
    system = (
        "You extract fields from an insurance policy document. Reply with JSON only. "
        "For each field give value, page (the page number it appears on) and quote "
        "(the exact text copied from that page that contains the value). "
        "Copy values exactly as written; never reformat dates or amounts. "
        "If a field is not clearly stated, use null for value, page and quote. Never guess. "
        "Only use a concrete value that this document states for this policy next to its own "
        "label. Use null when the text only talks about the field (for example 'quote your "
        "policy number', 'cover ends one year later'), when the value is an example, "
        "placeholder or illustration (for example XXXX-0000), or when it is a general rule "
        "rather than this policy's value. Dates must be actual calendar dates, not descriptions."
    )
    user = f"Fields:\n{fields}\n\nDocument:\n" + "\n\n".join(parts)
    return [Message(role="system", content=system), Message(role="user", content=user)]


_ILLUSTRATIVE = re.compile(
    r"\b(example|illustrat\w*|format only|e\.g\.|placeholder|dummy value)\b", re.IGNORECASE
)
_PLACEHOLDER_VALUE = re.compile(r"[Xx]{3,}")
_NEEDS_DIGIT = frozenset({"policy_number", "policy_start_date", "policy_end_date", "sum_insured"})


def _plausible(name: str, value: str, quote: str) -> bool:
    """Cheap code checks that the quoted text is a real value, not prose or an example.

    The quote check only proves the text is on the page; this rejects values that are not of the
    right shape (no digit in a date or number) or that the page itself marks as an illustration.
    """
    if name not in _NEEDS_DIGIT:
        return True  # names are free text; the prompt and the quote check cover them
    if not any(c.isdigit() for c in value):
        return False
    return not (_PLACEHOLDER_VALUE.search(value) or _ILLUSTRATIVE.search(quote))


def _find(needle: str, text: str, start: int = 0, end: int | None = None) -> re.Match[str] | None:
    """``needle`` in ``text``, ignoring case and allowing any whitespace between its words."""
    pattern = re.compile(r"\s+".join(map(re.escape, needle.split())), re.IGNORECASE)
    return pattern.search(text, start, len(text) if end is None else end)


def _locate(
    page: PageText, value: str, quote: str
) -> tuple[float | None, tuple[float, float, float, float] | None]:
    """Confidence and box of the words that make up the value inside the quote."""
    quoted = _find(quote, page.text)
    found = _find(value, page.text, *quoted.span()) if quoted else None
    if found is None:
        return None, None
    words = [w for w in page.words if w.start < found.end() and w.end > found.start()]
    if not words:
        return None, None
    scores = [w.confidence for w in words if w.confidence is not None]
    x0, y0, x1, y1 = zip(*(w.bbox for w in words), strict=True)
    return min(scores, default=None), (min(x0), min(y0), max(x1), max(y1))


def _verify(name: str, raw: object, doc: ExtractedDocument) -> FieldResult:
    if not isinstance(raw, dict):
        return _none(name)
    value, page, quote = raw.get("value"), raw.get("page"), raw.get("quote")
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return _none(name)
    if isinstance(page, bool) or not isinstance(page, int) or not isinstance(quote, str):
        return _none(name)
    value_s, quote_s = normalize(str(value)), normalize(quote)
    if not value_s or not quote_s or value_s.casefold() not in quote_s.casefold():
        return _none(name)
    if not _plausible(name, value_s, quote_s):
        return _none(name)
    found = next((p for p in doc.pages if p.number == page), None)
    if found is None or quote_s.casefold() not in normalize(found.text).casefold():
        return _none(name)
    confidence, bbox = _locate(found, value_s, quote_s)
    return FieldResult(name, value_s, page, quote_s, found.source, confidence, bbox)


async def extract_fields(
    doc: ExtractedDocument,
    gateway: ModelGateway,
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_chars: int = DEFAULT_MAX_CHARS,
    timeout_s: float | None = None,
) -> list[FieldResult]:
    """One EXTRACT call per document; every answer is verified against the page text."""
    start = time.monotonic()
    parsed: dict[str, Any] | None = None
    try:
        completion = await gateway.complete(
            Task.EXTRACT,
            _prompt(doc, max_pages, max_chars),
            json_schema=_schema(),
            timeout_s=timeout_s,
        )
        parsed = completion.parsed
    except Exception as exc:  # gateway errors must not lose the document
        log.warning("extract_fields gateway failure: %s", type(exc).__name__)
    if not isinstance(parsed, dict):
        results = [_none(n) for n in FIELD_NAMES]
    else:
        results = [_verify(n, parsed.get(n), doc) for n in FIELD_NAMES]  # unknown names ignored
    log.info(
        "extract_fields pages=%d found=%d/%d duration_ms=%d",
        len(doc.pages),
        sum(r.value is not None for r in results),
        len(results),
        int((time.monotonic() - start) * 1000),
    )
    return results
