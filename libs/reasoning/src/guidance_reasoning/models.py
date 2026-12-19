"""Pinned Slice 3 types shared by reasoning, orchestration and evals (see docs/SLICE-3.md)."""

from enum import StrEnum

from guidance_domain import Outcome, PageQuality, TextSource
from pydantic import BaseModel, ConfigDict, Field


class ClauseEffect(StrEnum):
    covers = "covers"
    excludes = "excludes"
    limits = "limits"
    waiting_period = "waiting_period"
    condition = "condition"
    other = "other"


class ClauseFinding(BaseModel):
    """One clause the model says applies. Kept only if ``quote`` is verbatim in the passage."""

    model_config = ConfigDict(frozen=True)

    passage_id: str
    page: int | None = None
    quote: str
    effect: ClauseEffect
    note: str = ""  # short paraphrase; must not contain numbers the user may rely on
    # set by code from the passage, never by the model: how the quoted text was read
    read_by: TextSource = TextSource.text_layer
    quality: PageQuality = PageQuality.good


class Analysis(BaseModel):
    """Structured ANALYSE output. ``outcome`` is downgraded by code when evidence is missing."""

    model_config = ConfigDict(frozen=True)

    outcome: Outcome = Outcome.cannot_determine
    findings: list[ClauseFinding] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
