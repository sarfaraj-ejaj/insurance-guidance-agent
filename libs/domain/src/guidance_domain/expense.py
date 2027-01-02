"""Health coverage per expense line (Slice 10).

Money is ``Decimal`` and is a string in JSON. ``None`` always means "not known".
"""

import hashlib
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from guidance_domain.models import Citation, Outcome, PageQuality, TextSource


class ExpenseCategory(StrEnum):
    room_rent = "room_rent"
    icu = "icu"
    nursing = "nursing"
    doctor_fees = "doctor_fees"
    surgery_and_theatre = "surgery_and_theatre"
    medicines = "medicines"
    consumables = "consumables"
    diagnostics = "diagnostics"
    implants_and_devices = "implants_and_devices"
    ambulance = "ambulance"
    admin_charges = "admin_charges"
    other = "other"  # always cannot_determine


class TermKind(StrEnum):
    cover = "cover"
    exclusion = "exclusion"
    limit = "limit"
    copay = "copay"
    deductible = "deductible"
    proportionate_deduction = "proportionate_deduction"


class LimitBasis(StrEnum):
    per_day = "per_day"
    per_hospitalisation = "per_hospitalisation"
    not_computable = "not_computable"


class ExpenseReason(StrEnum):
    """Why a line, or a figure on it, is as it is. ``assess`` emits these; wording renders them."""

    # The outcome.
    other_category = "other_category"
    no_clause = "no_clause"
    conflicting_clauses = "conflicting_clauses"
    unaccounted_clause = "unaccounted_clause"
    unreadable_pages = "unreadable_pages"
    poor_scan = "poor_scan"
    # The figure.
    conflicting_figures = "conflicting_figures"
    conditions = "conditions"
    period_limit = "period_limit"  # per year, illness, eye or lifetime
    room_type = "room_type"
    scanned_text = "scanned_text"
    sum_insured_unknown = "sum_insured_unknown"
    figure_not_read = "figure_not_read"
    no_limit_stated = "no_limit_stated"
    copay_omitted_deductible = "copay_omitted_deductible"
    proportionate_deduction_possible = "proportionate_deduction_possible"


class BillNoteCode(StrEnum):
    copay = "copay"
    deductible = "deductible"
    sum_insured_exceeded = "sum_insured_exceeded"
    proportionate_deduction = "proportionate_deduction"
    unreadable_pages = "unreadable_pages"
    scanned_document = "scanned_document"


_DAILY = {ExpenseCategory.room_rent, ExpenseCategory.icu}

# A typed bill amount: above zero, paise at most, at most 10 crore.
_BillAmount = Annotated[Decimal, Field(gt=0, le=Decimal("100000000"), decimal_places=2)]
# A computed or summed figure. No upper bound: a cap times days can exceed a bill line.
_Money = Annotated[Decimal, Field(ge=0, decimal_places=2)]
_Percent = Annotated[Decimal, Field(gt=0, le=100)]
_Id = Annotated[str, Field(min_length=1)]


class ExpenseLine(BaseModel):
    """One typed line of a hospital bill. ``days`` is for room rent and ICU only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    category: ExpenseCategory
    amount: _BillAmount
    days: int | None = Field(default=None, ge=1, le=365)

    @model_validator(mode="after")
    def _check_days(self) -> Self:
        if (self.category in _DAILY) != (self.days is not None):
            raise ValueError("days is required for room_rent and icu, and not accepted otherwise")
        return self


class ExpenseRequest(BaseModel):
    """What the user provides. The sum insured is read from the documents, never typed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    policy_document_id: _Id
    supporting_document_ids: list[_Id] = Field(default_factory=list, max_length=3)
    admission_date: date | None = None
    lines: list[ExpenseLine] = Field(min_length=1, max_length=30)


class PolicyTerm(BaseModel):
    """A verbatim policy quote and what it is about. ``category`` None means all categories."""

    model_config = ConfigDict(frozen=True)

    kind: TermKind
    category: ExpenseCategory | None
    passage_id: _Id
    quote: str = Field(pattern=r"\S")
    page: int | None
    read_by: TextSource
    quality: PageQuality

    @property
    def citation_id(self) -> str:
        """The id of this quote's ``Citation``: one per passage and quote."""
        digest = hashlib.sha256(self.quote.encode()).hexdigest()[:12]
        return f"{self.passage_id}#{digest}"


class LimitRule(BaseModel):
    """A figure parsed from one verified quote.

    ``flat`` together with ``percent_of_sum_insured`` means the lower of the two.
    A co-payment has ``percent_copay`` only, and no basis.
    """

    model_config = ConfigDict(frozen=True)

    basis: LimitBasis | None = None
    flat: Annotated[Decimal, Field(gt=0, decimal_places=2)] | None = None
    percent_of_sum_insured: _Percent | None = None
    percent_copay: _Percent | None = None

    @model_validator(mode="after")
    def _check_shape(self) -> Self:
        has_cap = self.flat is not None or self.percent_of_sum_insured is not None
        if (self.basis is None) != (self.percent_copay is not None):
            raise ValueError("percent_copay is set exactly when there is no basis")
        wants_cap = self.basis in (LimitBasis.per_day, LimitBasis.per_hospitalisation)
        if wants_cap != has_cap:
            raise ValueError("a cap figure is set exactly for per_day and per_hospitalisation")
        return self


class LineResult(BaseModel):
    """The result for one bill line. ``texts`` are fixed sentences added by rendering."""

    model_config = ConfigDict(frozen=True)

    index: int = Field(ge=0)  # position in the request, from 0
    category: ExpenseCategory
    amount: _BillAmount
    days: int | None = Field(default=None, ge=1, le=365)
    outcome: Outcome
    reason_codes: list[ExpenseReason] = Field(default_factory=list)
    limit_amount: _Money | None = None  # per-day cap x days; category caps are in CategoryLimit
    above_limit: _Money | None = None
    copay_percent: _Percent | None = None
    copay_amount: _Money | None = None
    texts: list[str] = Field(default_factory=list)
    citation_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_invariants(self) -> Self:
        if self.category is ExpenseCategory.other and self.outcome is not Outcome.cannot_determine:
            raise ValueError("category other is always cannot_determine")
        if (self.limit_amount is None) != (self.above_limit is None):
            raise ValueError("limit_amount and above_limit are set together")
        if self.copay_amount is not None and self.copay_percent is None:
            raise ValueError("copay_amount needs copay_percent")
        has_figure = self.limit_amount is not None or self.copay_percent is not None
        if has_figure and self.outcome is not Outcome.appears_covered_with_limits:
            raise ValueError("figures are only allowed with appears_covered_with_limits")
        return self


class CategoryLimit(BaseModel):
    """A per-hospitalisation cap compared with the category's total on this bill."""

    model_config = ConfigDict(frozen=True)

    category: ExpenseCategory
    total: _Money
    limit_amount: _Money
    above_limit: _Money
    citation_ids: list[str] = Field(default_factory=list)


class BillNote(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: BillNoteCode
    text: str = ""  # added by rendering
    citation_ids: list[str] = Field(default_factory=list)


class ExpenseAssessment(BaseModel):
    """The whole response. Nothing is stored. There is deliberately no total of payable."""

    model_config = ConfigDict(frozen=True)

    lines: list[LineResult] = Field(min_length=1, max_length=30)
    category_limits: list[CategoryLimit] = Field(default_factory=list)
    bill_notes: list[BillNote] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)
    notices: list[str] = Field(default_factory=list)
    disclaimer: str = ""  # added by rendering; the safety check rejects it if still empty

    @model_validator(mode="after")
    def _check_invariants(self) -> Self:
        if [line.index for line in self.lines] != list(range(len(self.lines))):
            raise ValueError("line indexes are 0, 1, 2, ... in order")
        ids = {c.id for c in self.citations}
        if len(ids) != len(self.citations):
            raise ValueError("citation ids must be unique")
        holders = [*self.lines, *self.category_limits, *self.bill_notes]
        if any(cid not in ids for holder in holders for cid in holder.citation_ids):
            raise ValueError("unknown citation id")
        return self
