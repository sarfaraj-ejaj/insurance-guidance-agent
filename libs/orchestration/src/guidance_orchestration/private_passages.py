"""Pure helpers for private passages (no database imports, so the flow stays testable)."""

import re
from typing import Any

from guidance_domain import PageQuality, Passage, SourceType, TextSource

_PAGE = re.compile(r"^page (\d+)")


def page_of(passage: Passage) -> int | None:
    """Page number encoded in ``Passage.section`` by ``row_to_passage`` (None if unknown)."""
    m = _PAGE.match(passage.section or "")
    return int(m.group(1)) if m else None


def row_to_passage(row: dict[str, Any]) -> Passage:
    page, heading = row.get("page"), row.get("heading")
    parts = ([f"page {page}"] if page is not None else []) + ([str(heading)] if heading else [])
    return Passage(
        id=str(row["id"]),
        source_id=str(row["document_id"]),  # the real document id
        title="Your uploaded document",
        section=" / ".join(parts) or None,
        text=str(row["text"]),
        # Rows carry no document kind; user_policy is what check_answer needs for policy_says.
        source_type=SourceType.user_policy,
        text_source=TextSource(row.get("text_source") or "text_layer"),
        quality=PageQuality(row.get("quality") or "good"),
    )
