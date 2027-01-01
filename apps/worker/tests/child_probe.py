"""A parse function with light imports, so it shows what the child itself loads."""

import sys

from guidance_ingestion import ExtractedDocument, PageText


def loaded_modules(data: bytes, content_type: str) -> ExtractedDocument:
    return ExtractedDocument([PageText(1, " ".join(sorted(sys.modules)))])
