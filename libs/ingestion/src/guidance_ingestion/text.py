"""Shared text helpers: whitespace normalisation and heading detection."""

import re

_WS = re.compile(r"\s+")
_NUMBERED = re.compile(r"^(\d+(\.\d+)*[.)]?|[A-Z][.)]|\([a-z0-9]{1,3}\))\s+\S")
_SECTION = re.compile(r"^(SECTION|PART|CHAPTER|SCHEDULE|ANNEXURE)\s+\w+", re.IGNORECASE)
_LIST_ITEM = re.compile(r"^([-*\u2022]|\([a-z0-9]{1,3}\)|[a-z][.)]|\d+\))\s+\S")
_MAX_HEADING = 70


def normalize(text: str) -> str:
    """Collapse all whitespace (including newlines) to single spaces and strip."""
    return _WS.sub(" ", text).strip()


def is_list_item(line: str) -> bool:
    return bool(_LIST_ITEM.match(line))


def is_heading(line: str) -> bool:
    """A short line that is numbered ("1. Definitions"), a SECTION line, or all uppercase."""
    s = line.strip()
    if not s or len(s) > _MAX_HEADING:
        return False
    if s.endswith((",", ";")):
        return False
    if _SECTION.match(s):
        return True
    letters = [c for c in s if c.isalpha()]
    if letters and len(letters) >= 3 and all(c.isupper() for c in letters):
        return True
    m = re.match(r"^\d+(\.\d+)*[.)]?\s+(\S.*)$", s)
    return bool(m and not s.endswith(".") and len(s.split()) <= 8)
