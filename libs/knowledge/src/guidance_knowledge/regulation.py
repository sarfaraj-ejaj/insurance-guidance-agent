"""Split regulatory page text into clauses, and hash a version for two-person approval.

No text is dropped: the words of all returned clauses, in order, are the words of the input.
"""

import dataclasses
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Any

from guidance_knowledge.chunking import MAX_CHILD_WORDS, content_hash, slugify

# "4.", "4.2", "12A.1" followed by a capital, quote or bracket. Sub-items such as "(a)" do not
# split, so conditions stay with their clause.
_CLAUSE = re.compile(r"(?P<ref>(?P<top>\d{1,3})[A-Z]?(?:(?:\.\d{1,3})+\.?|\.))\s+(?=[A-Z(\"'“‘])")
_HEADING = re.compile(
    r"(?P<kind>CHAPTER|Chapter|PART|Part|SCHEDULE|Schedule|ANNEXURE|Annexure|APPENDIX|Appendix)"
    r"(?:\s*[-–—:]?\s*(?:[IVXL]+|\d{1,3}|[A-Z]))?(?:\s*[-–—:]\s*.*)?"
)
# Headings under which clause numbering starts again, so the ref must name them.
_OWN_NUMBERING = {"schedule", "annexure", "appendix"}
_LIST_INTRO = (":", "-", "–", "—")


@dataclass(frozen=True)
class RegClause:
    clause_ref: str | None  # None: unnumbered text, chunked by page
    page: int
    heading: str | None
    text: str


def segment_regulation(pages: list[tuple[int, str]]) -> list[RegClause]:
    """``pages`` is ``(page number, text)``. A clause running onto a new page is split there."""
    out: list[RegClause] = []
    ref: str | None = None
    heading: str | None = None
    prefix = ""
    top = 0  # number of the current top-level clause under this heading
    in_list = False  # the current clause introduced a numbered list
    for page, text in pages:
        buf: list[str] = []
        body = False  # buf holds more than heading lines
        for line in (raw.strip() for raw in text.split("\n")):
            if not line:
                continue
            if found := _HEADING.fullmatch(line):
                if body:
                    out += _emit(ref, page, heading, buf)
                    buf, body = [], False
                heading, ref, top, in_list = line, None, 0, False
                prefix = f"{line}, " if found["kind"].lower() in _OWN_NUMBERING else ""
                buf.append(line)
                continue
            if buf and not body and line.isupper() and not _CLAUSE.match(line):
                heading = f"{heading} {line}"  # title line under "CHAPTER II"
                buf.append(line)
                continue
            clause = _CLAUSE.match(line)
            # A plain "1." that does not go up, after "... the following:", is a list item.
            item = clause and in_list and "." not in clause["ref"].rstrip(".")
            if clause and not (item and int(clause["top"]) <= top):
                if body:
                    out += _emit(ref, page, heading, buf)
                    buf = []
                ref = prefix + clause["ref"].rstrip(".")
                top, in_list = int(clause["top"]), False
            in_list = in_list or line.endswith(_LIST_INTRO)
            buf.append(line)
            body = True
        if buf:
            out += _emit(ref, page, heading, buf)
    return out


def _emit(ref: str | None, page: int, heading: str | None, lines: list[str]) -> list[RegClause]:
    """One clause, or several if longer than ``MAX_CHILD_WORDS``."""
    parts: list[list[str]] = [[]]
    count = 0
    for line in lines:
        words = line.split()
        if len(words) <= MAX_CHILD_WORDS:
            pieces = [line]
        else:
            pieces = [
                " ".join(words[i : i + MAX_CHILD_WORDS])
                for i in range(0, len(words), MAX_CHILD_WORDS)
            ]
        for piece in pieces:
            n = len(piece.split())
            if parts[-1] and count + n > MAX_CHILD_WORDS:
                parts.append([])
                count = 0
            parts[-1].append(piece)
            count += n
    return [RegClause(ref, page, heading, "\n".join(p)) for p in parts]


def regulation_passage_ids(
    document_id: str, version_id: str, clauses: Sequence[RegClause]
) -> list[str]:
    """``<document>.<version>.<clause>.<n>``; unnumbered text uses ``p<page>`` as the clause."""
    seen: dict[str, int] = {}
    ids: list[str] = []
    for c in clauses:
        key = slugify(c.clause_ref) if c.clause_ref else f"p{c.page}"
        seen[key] = seen.get(key, 0) + 1
        ids.append(f"{document_id}.{version_id}.{key}.{seen[key]}")
    return ids


def content_hash_version(metadata: Mapping[str, object], passages: Sequence[object]) -> str:
    """SHA-256 over the metadata and every passage, in the order given.

    Passages are mappings or dataclass instances. Every field given is hashed, so pass what the
    approver sees (include the file hash in ``metadata``; leave out embeddings), and pass
    passages in a stable order.
    """
    return content_hash("library-version-1", _canonical(metadata), *map(_canonical, passages))


def _canonical(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=_plain
    )


def _plain(value: object) -> Any:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return dict(value)  # pyright: ignore[reportUnknownArgumentType]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    raise TypeError(f"cannot hash a value of type {type(value).__name__}")
