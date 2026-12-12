from datetime import datetime
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_DISCLAIMER = "Guidance only. Your insurer decides the claim."


class LineOfBusiness(StrEnum):
    health = "health"
    motor = "motor"
    life = "life"
    general = "general"


class SourceType(StrEnum):
    user_policy = "user_policy"
    user_schedule = "user_schedule"
    user_document = "user_document"
    regulation = "regulation"
    public_info = "public_info"


class Basis(StrEnum):
    policy_says = "policy_says"
    regulation_says = "regulation_says"
    based_on_documents = "based_on_documents"
    user_stated = "user_stated"
    calculated = "calculated"
    general_information = "general_information"


class Outcome(StrEnum):
    appears_covered = "appears_covered"
    appears_covered_with_limits = "appears_covered_with_limits"
    appears_not_covered = "appears_not_covered"
    cannot_determine = "cannot_determine"


class Support(StrEnum):
    well_supported = "well_supported"
    partly_supported = "partly_supported"
    cannot_determine = "cannot_determine"


_USER_SOURCES = {SourceType.user_policy, SourceType.user_schedule, SourceType.user_document}
_POLICY_SOURCES = {SourceType.user_policy, SourceType.user_schedule}


class Citation(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    source_type: SourceType
    document_id: str | None = None
    version: str | None = None
    page: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    quote: str
    passage_id: str | None = None


class AnswerClaim(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str
    basis: Basis
    citation_ids: list[str] = Field(default_factory=list)


class Answer(BaseModel):
    answer_id: str
    question_id: str
    outcome: Outcome
    support: Support
    claims: list[AnswerClaim] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    disclaimer: str = DEFAULT_DISCLAIMER
    generated_at: datetime

    @field_validator("disclaimer")
    @classmethod
    def _disclaimer_not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("disclaimer must not be empty")
        return v

    @model_validator(mode="after")
    def _check_invariants(self) -> Self:
        by_id = {c.id: c for c in self.citations}
        if len(by_id) != len(self.citations):
            raise ValueError("citation ids must be unique")
        if self.outcome is Outcome.cannot_determine and self.support is Support.well_supported:
            raise ValueError("cannot_determine outcome cannot be well_supported")
        required: dict[Basis, set[SourceType]] = {
            Basis.policy_says: _POLICY_SOURCES,
            Basis.regulation_says: {SourceType.regulation},
            Basis.based_on_documents: _USER_SOURCES,
        }
        for claim in self.claims:
            missing = [cid for cid in claim.citation_ids if cid not in by_id]
            if missing:
                raise ValueError(f"claim cites unknown citation ids: {missing}")
            allowed = required.get(claim.basis)
            if allowed and not any(by_id[c].source_type in allowed for c in claim.citation_ids):
                raise ValueError(
                    f"basis {claim.basis.value} needs a cited source of {sorted(allowed)}"
                )
        return self
