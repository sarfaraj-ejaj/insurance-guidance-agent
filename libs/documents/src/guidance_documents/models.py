from enum import StrEnum


class DocStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    READY = "ready"
    NEEDS_REVIEW = "needs_review"
    FAILED = "failed"


class DocKind(StrEnum):
    POLICY = "policy"
    CLAIM_FORM = "claim_form"
    BILL = "bill"
    OTHER = "other"
