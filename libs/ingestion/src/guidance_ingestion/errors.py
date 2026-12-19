"""Ingestion errors. Messages are fixed text: never document content, paths or engine output."""

from guidance_core.errors import GuidanceError


class NoTextLayer(GuidanceError):
    """The document has no usable text layer (scan or image): needs OCR or review."""

    code = "no_text_layer"
    status = 422


class UnreadableDocument(GuidanceError):
    code = "unreadable_document"
    status = 422


class OcrFailed(UnreadableDocument):
    """The engine could not process a page (crash, bad output, too much output)."""


class OcrTimeout(GuidanceError):
    code = "ocr_timeout"
    status = 422


class OcrUnavailable(GuidanceError):
    """The engine is not installed or cannot start: transient, a deployment fault."""

    code = "ocr_unavailable"
    status = 503
