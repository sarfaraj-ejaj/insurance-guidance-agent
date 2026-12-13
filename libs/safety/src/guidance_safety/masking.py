"""Mask personal identifiers. Originals are never returned or logged."""

import re
from dataclasses import dataclass

# \d matches Unicode decimal digits (Arabic-Indic, Devanagari, fullwidth...), on purpose.
_SEP = r"[\s\-\u2010-\u2015]?"
_NOT_ALNUM_BEFORE = r"(?<![A-Za-z0-9_])"
_NOT_ALNUM_AFTER = r"(?![A-Za-z0-9_])"

_EMAIL = re.compile(r"[\w.+\-]+\s?@\s?[\w\-]+(?:\.[\w\-]+)+")
_PHONE = re.compile(
    r"(?<!\d)(?:(?:\+|00)\s?91" + _SEP + r"|91" + _SEP + r"|0)?[6-9]\d{4}" + _SEP + r"\d{5}(?!\d)"
)
_AADHAAR = re.compile(r"(?<!\d)\d{4}" + _SEP + r"\d{4}" + _SEP + r"\d{4}(?!\d)")
_PAN = re.compile(
    _NOT_ALNUM_BEFORE + r"[A-Za-z]{5}" + _SEP + r"\d{4}" + _SEP + r"[A-Za-z]" + _NOT_ALNUM_AFTER
)

# Order matters: email first, then phone (a +91 number has 12 digits), then Aadhaar, then PAN.
_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("email", "[EMAIL]", _EMAIL),
    ("phone", "[PHONE]", _PHONE),
    ("aadhaar", "[AADHAAR]", _AADHAAR),
    ("pan", "[PAN]", _PAN),
)


@dataclass(frozen=True)
class MaskResult:
    text: str
    kinds: list[str]


def mask_identifiers(text: str) -> MaskResult:
    kinds: list[str] = []
    for kind, token, pattern in _RULES:
        text, count = pattern.subn(token, text)
        if count:
            kinds.append(kind)
    return MaskResult(text=text, kinds=kinds)
