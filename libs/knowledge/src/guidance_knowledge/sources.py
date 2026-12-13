"""Load markdown sources with YAML front matter."""

from dataclasses import dataclass
from pathlib import Path

import yaml
from guidance_domain import LineOfBusiness, SourceType

_REQUIRED = ("id", "title", "version", "line_of_business", "source_type", "language", "status")


class SourceError(ValueError):
    """A source file is malformed."""


@dataclass(frozen=True)
class SourceDoc:
    id: str
    title: str
    version: str
    line_of_business: LineOfBusiness
    source_type: SourceType
    language: str
    status: str
    body: str


def parse_source(raw: str, origin: str = "<string>") -> SourceDoc:
    if not raw.startswith("---"):
        raise SourceError(f"{origin}: missing front matter")
    parts = raw.split("---", 2)
    if len(parts) < 3:
        raise SourceError(f"{origin}: unterminated front matter")
    meta = yaml.safe_load(parts[1])
    if not isinstance(meta, dict):
        raise SourceError(f"{origin}: front matter is not a mapping")
    missing = [k for k in _REQUIRED if k not in meta]
    if missing:
        raise SourceError(f"{origin}: missing front matter keys {missing}")
    try:
        return SourceDoc(
            id=str(meta["id"]),
            title=str(meta["title"]),
            version=str(meta["version"]),
            line_of_business=LineOfBusiness(meta["line_of_business"]),
            source_type=SourceType(meta["source_type"]),
            language=str(meta["language"]),
            status=str(meta["status"]),
            body=parts[2].strip(),
        )
    except ValueError as e:
        raise SourceError(f"{origin}: {e}") from e


def load_sources(directory: str | Path) -> list[SourceDoc]:
    """Load every ``*.md`` file in ``directory`` (sorted by name)."""
    docs = [
        parse_source(p.read_text(encoding="utf-8"), p.name)
        for p in sorted(Path(directory).glob("*.md"))
    ]
    ids = [d.id for d in docs]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise SourceError(f"duplicate source ids: {dupes}")
    return docs
