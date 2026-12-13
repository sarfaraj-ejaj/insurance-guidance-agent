"""Split a source into parents (sections) and children (sentence-aligned windows)."""

import hashlib
import math
import re
from dataclasses import dataclass

from guidance_knowledge.sources import SourceDoc

MAX_CHILD_WORDS = 300
_HEADING = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class Chunk:
    id: str
    parent_id: str
    source_id: str
    title: str
    section: str
    text: str
    parent_text: str
    version: str
    content_hash: str


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "section"


def _words(s: str) -> int:
    return len(s.split())


def split_children(text: str, max_words: int = MAX_CHILD_WORDS) -> list[str]:
    """Pack whole sentences into balanced windows of at most ~``max_words`` words."""
    total = _words(text)
    if total <= max_words:
        return [text]
    sentences = _SENTENCE_END.split(text)
    n = math.ceil(total / max_words)
    target = total / n
    out: list[list[str]] = [[]]
    count = 0
    for s in sentences:
        if count >= target and len(out) < n:
            out.append([])
            count = 0
        out[-1].append(s)
        count += _words(s)
    return [" ".join(c) for c in out]


def content_hash(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def chunk(doc: SourceDoc) -> list[Chunk]:
    """Parent = text under a ``##`` heading. Ids: ``<source>.<section-slug>.<n>`` (n from 1)."""
    matches = list(_HEADING.finditer(doc.body))
    chunks: list[Chunk] = []
    seen: dict[str, int] = {}
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(doc.body)
        parent_text = " ".join(doc.body[m.end() : end].split())
        if not parent_text:
            continue
        section = m.group(1)
        slug = slugify(section)
        seen[slug] = seen.get(slug, 0) + 1
        if seen[slug] > 1:
            slug = f"{slug}-{seen[slug]}"
        parent_id = f"{doc.id}.{slug}"
        for n, child in enumerate(split_children(parent_text), start=1):
            chunks.append(
                Chunk(
                    id=f"{parent_id}.{n}",
                    parent_id=parent_id,
                    source_id=doc.id,
                    title=doc.title,
                    section=section,
                    text=child,
                    parent_text=parent_text,
                    version=doc.version,
                    content_hash=content_hash(
                        child, parent_text, doc.title, section, doc.version, doc.language
                    ),
                )
            )
    return chunks
