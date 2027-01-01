from datetime import date, datetime
from enum import StrEnum
from typing import Any, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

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


class Intent(StrEnum):
    general_question = "general_question"
    account_specific = "account_specific"
    approval_guarantee = "approval_guarantee"
    fraud_or_deception = "fraud_or_deception"
    out_of_scope = "out_of_scope"
    smalltalk = "smalltalk"


class Behaviour(StrEnum):
    answer = "answer"
    abstain = "abstain"
    refuse = "refuse"
    ask_clarification = "ask_clarification"
    redirect_to_signin = "redirect_to_signin"


_USER_SOURCES = {SourceType.user_policy, SourceType.user_schedule, SourceType.user_document}
_POLICY_SOURCES = {SourceType.user_policy, SourceType.user_schedule}


class TextSource(StrEnum):
    """Where a piece of text was read from: the file's own text, or a scanned image."""

    text_layer = "text_layer"
    ocr = "ocr"


class PageQuality(StrEnum):
    good = "good"
    poor = "poor"
    unreadable = "unreadable"


class VersionState(StrEnum):
    """Where one version of a library document is in preparation and two-person review."""

    draft = "draft"
    processing = "processing"
    in_preparation = "in_preparation"
    submitted = "submitted"
    returned = "returned"
    approved = "approved"
    superseded = "superseded"
    withdrawn = "withdrawn"


class TemporalBasis(StrEnum):
    """Which date picks the version of a document: the claim's event date, or today."""

    event_date = "event_date"
    current = "current"


class FieldAction(StrEnum):
    """What the user did with a field. ``rejected``: not my value, and I cannot give one."""

    confirmed = "confirmed"
    corrected = "corrected"
    rejected = "rejected"


CRITICAL_FIELDS: frozenset[str] = frozenset(
    {"sum_insured", "policy_start_date", "policy_end_date", "insured_name", "policy_number"}
)


def usable_value(
    read_value: str | None,
    read_by: TextSource,
    action: FieldAction | None,
    user_value: str | None,
) -> str | None:
    """The only value that may be calculated with or stated as the user's own (Slice 6, D5).

    The user's confirmed or corrected value, else a text-layer reading, else nothing. A reading
    of a scan is never usable by itself; confidence is deliberately not an input.
    """
    if action is FieldAction.confirmed or action is FieldAction.corrected:
        return user_value
    if action is None and read_by is TextSource.text_layer:
        return read_value
    return None


class FieldState(BaseModel):
    """One document field: the machine reading plus the user's latest confirmation."""

    model_config = ConfigDict(frozen=True)

    name: str
    read_value: str | None
    read_by: TextSource
    confidence: float | None
    action: FieldAction | None
    user_value: str | None
    version: int = Field(ge=0)  # 0 = no confirmation

    @model_validator(mode="after")
    def _check_invariants(self) -> Self:
        gives_value = self.action in (FieldAction.confirmed, FieldAction.corrected)
        if gives_value != (self.user_value is not None):
            raise ValueError("user_value is set exactly when the action is confirmed or corrected")
        if (self.action is None) != (self.version == 0):
            raise ValueError("version is 0 exactly when there is no action")
        return self

    @computed_field
    @property
    def needs_confirmation(self) -> bool:
        return (
            self.name in CRITICAL_FIELDS
            and self.read_by is TextSource.ocr
            and self.action is None
            and self.read_value is not None
        )

    @computed_field
    @property
    def usable_value(self) -> str | None:
        return usable_value(self.read_value, self.read_by, self.action, self.user_value)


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
    read_by: TextSource = TextSource.text_layer
    # Library citations only; None means not known.
    publisher: str | None = None
    reference_no: str | None = None
    issued_on: date | None = None
    effective_from: date | None = None
    effective_to: date | None = None  # exclusive
    clause_ref: str | None = None
    source_url: str | None = None


class Passage(BaseModel):
    """A retrievable knowledge passage. ``text`` is the full parent clause."""

    model_config = ConfigDict(frozen=True)

    id: str
    source_id: str
    title: str
    section: str | None = None
    text: str
    version: str | None = None
    language: str = "en"
    line_of_business: LineOfBusiness | None = None
    source_type: SourceType
    score: float | None = None
    text_source: TextSource = TextSource.text_layer
    quality: PageQuality = PageQuality.good
    page: int | None = None
    # Library passages only; None means not known.
    publisher: str | None = None
    reference_no: str | None = None
    issued_on: date | None = None
    effective_from: date | None = None
    effective_to: date | None = None  # exclusive
    clause_ref: str | None = None
    source_url: str | None = None


class ClaimType(StrEnum):
    cashless = "cashless"
    reimbursement = "reimbursement"
    pre_authorisation = "pre_authorisation"


class ItemCategory(StrEnum):
    deadline = "deadline"
    document = "document"
    step = "step"
    escalation = "escalation"
    general = "general"


class ItemState(StrEnum):
    todo = "todo"
    done = "done"
    not_applicable = "not_applicable"


class ChecklistItem(BaseModel):
    """One line of a personal claim checklist. Deliberately has no outcome field."""

    model_config = ConfigDict(frozen=True)

    item_code: str
    category: ItemCategory
    found: bool
    label_code: str
    basis: Basis | None = None
    citation: Citation | None = None
    rule: dict[str, Any] | None = None
    due_date: date | None = None
    conflict: bool = False
    state: ItemState = ItemState.todo

    @model_validator(mode="after")
    def _check_invariants(self) -> Self:
        if self.found != (self.basis is not None):
            raise ValueError("found must be true exactly when basis is set")
        if not self.found:
            if (
                self.citation is not None
                or self.rule is not None
                or self.due_date is not None
                or self.conflict
            ):
                raise ValueError("a not-found item carries no citation, rule, due date or conflict")
            return self
        cite = self.citation
        if self.basis is Basis.policy_says:
            if cite is None or not cite.quote.strip():
                raise ValueError("policy_says needs a citation with a non-empty quote")
        elif self.basis is Basis.general_information:
            if cite is None or not cite.passage_id or not cite.version:
                raise ValueError("general_information needs a citation with passage id and version")
        elif self.basis is Basis.regulation_says:
            if (
                cite is None
                or cite.source_type is not SourceType.regulation
                or not cite.quote.strip()
                or not cite.passage_id
                or not cite.version
            ):
                raise ValueError(
                    "regulation_says needs a regulation citation with quote, passage id and version"
                )
        else:
            raise ValueError("basis must be policy_says, regulation_says or general_information")
        if self.due_date is not None and self.basis is not Basis.policy_says:
            raise ValueError("due_date is only allowed with policy_says")
        return self


class Stage(StrEnum):
    """Fixed progress labels for a chat answer. Never text from users or documents."""

    classifying = "classifying"
    retrieving = "retrieving"
    analysing = "analysing"
    verifying = "verifying"
    composing = "composing"


class ClaimStatus(StrEnum):
    generating = "generating"
    ready = "ready"
    failed = "failed"


class ClaimProgress(BaseModel):
    model_config = ConfigDict(frozen=True)

    done: int = Field(ge=0)
    total: int = Field(ge=0)

    @model_validator(mode="after")
    def _check_bounds(self) -> Self:
        if self.done > self.total:
            raise ValueError("done must not exceed total")
        return self


class ClaimCase(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    claim_type: ClaimType
    policy_document_id: str
    admission_date: date | None = None
    discharge_date: date | None = None
    event_date: date | None = None
    generator_version: str
    catalogue_version: str
    generated_at: datetime
    items: list[ChecklistItem]
    disclaimer: str
    status: ClaimStatus = ClaimStatus.ready
    progress: ClaimProgress | None = None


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
