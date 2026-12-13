"""Heading-aware clause segmentation. Never drops text."""

from dataclasses import dataclass

from guidance_ingestion.extract import ExtractedDocument
from guidance_ingestion.text import is_heading


@dataclass(frozen=True)
class Clause:
    id: str  # p<page>.c<n>, n counted from 1 within the page
    page: int
    heading: str | None
    text: str  # includes the heading line, so clause texts cover the page text


def segment_clauses(doc: ExtractedDocument) -> list[Clause]:
    clauses: list[Clause] = []
    for page in doc.pages:
        heading: str | None = None
        buf: list[str] = []
        groups: list[tuple[str | None, list[str]]] = []
        for line in page.text.split("\n"):
            if not line.strip():
                continue
            if is_heading(line):
                # consecutive headings (e.g. "SECTION 4" / "EXCLUSIONS") stay in one clause
                if buf and not all(is_heading(b) for b in buf):
                    groups.append((heading, buf))
                    buf, heading = [], line
                else:
                    heading = line if heading is None else f"{heading} {line}"
            buf.append(line)
        if buf:
            groups.append((heading, buf))
        for n, (head, lines) in enumerate(groups, 1):
            clauses.append(Clause(f"p{page.number}.c{n}", page.number, head, "\n".join(lines)))
    return clauses
