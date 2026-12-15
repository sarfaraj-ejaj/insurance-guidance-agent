"""ANALYSE reply schema, lenient parsing and code-side verification of findings."""

from typing import Any

from guidance_domain import Outcome, Passage, SourceType
from pydantic import ValidationError

from guidance_reasoning.models import Analysis, ClauseEffect, ClauseFinding

_USER_SOURCES = {SourceType.user_policy, SourceType.user_schedule, SourceType.user_document}
_LIMITING = {ClauseEffect.limits, ClauseEffect.waiting_period, ClauseEffect.condition}

MISSING_UNVERIFIED = "The policy text for this could not be verified."
MISSING_CONFLICT = "The documents contain conflicting clauses on this."
MISSING_NO_SUPPORT = "No verified clause supports the stated outcome."


def analysis_json_schema() -> dict[str, Any]:
    """JSON schema for the model's ANALYSE reply (matches ``Analysis``)."""
    strings = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "object",
        "properties": {
            "outcome": {"type": "string", "enum": [o.value for o in Outcome]},
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "passage_id": {"type": "string"},
                        "page": {"type": ["integer", "null"]},
                        "quote": {"type": "string"},
                        "effect": {"type": "string", "enum": [e.value for e in ClauseEffect]},
                        "note": {"type": "string"},
                    },
                    "required": ["passage_id", "quote", "effect"],
                    "additionalProperties": False,
                },
            },
            "missing": strings,
            "assumptions": strings,
        },
        "required": ["outcome", "findings"],
        "additionalProperties": False,
    }


def _str_list(value: object) -> list[str] | None:
    if value is None:
        return []
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    return None


def parse_analysis(data: object) -> Analysis | None:
    """Build an ``Analysis`` from decoded model JSON; ``None`` if unusable. Extra keys ignored."""
    if not isinstance(data, dict):
        return None
    try:
        outcome = Outcome(data.get("outcome"))
    except ValueError:
        return None
    raw = data.get("findings", [])
    if not isinstance(raw, list):
        return None
    findings: list[ClauseFinding] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        page = item.get("page")
        note = item.get("note", "")
        if (
            not isinstance(item.get("passage_id"), str)
            or not isinstance(item.get("quote"), str)
            or not isinstance(item.get("effect"), str)
            or (page is not None and (not isinstance(page, int) or isinstance(page, bool)))
            or not isinstance(note, str)
        ):
            return None
        try:
            findings.append(
                ClauseFinding(
                    passage_id=item["passage_id"],
                    page=page,
                    quote=item["quote"],
                    effect=ClauseEffect(item["effect"]),
                    note=note,
                )
            )
        except (ValueError, ValidationError):
            return None
    missing = _str_list(data.get("missing"))
    assumptions = _str_list(data.get("assumptions"))
    if missing is None or assumptions is None:
        return None
    return Analysis(outcome=outcome, findings=findings, missing=missing, assumptions=assumptions)


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


def _downgrade(analysis: Analysis, findings: list[ClauseFinding], reason: str) -> Analysis:
    missing = list(analysis.missing)
    if reason not in missing:
        missing.append(reason)
    return analysis.model_copy(
        update={"outcome": Outcome.cannot_determine, "findings": findings, "missing": missing}
    )


def verify_analysis(analysis: Analysis, passages: list[Passage]) -> Analysis:
    """Keep only findings whose quote is verbatim in a user-source passage, then never upgrade.

    The outcome is only ever downgraded (towards ``cannot_determine`` or to "with limits").
    """
    texts: dict[str, list[str]] = {}
    for p in passages:
        if p.source_type in _USER_SOURCES:
            texts.setdefault(p.id, []).append(_norm(p.text))

    kept: list[ClauseFinding] = []
    for f in analysis.findings:
        quote = _norm(f.quote)
        if quote and any(quote in t for t in texts.get(f.passage_id, [])):
            kept.append(f)

    outcome = analysis.outcome
    if outcome is Outcome.cannot_determine:
        return analysis.model_copy(update={"findings": kept})
    if not kept:
        return _downgrade(analysis, kept, MISSING_UNVERIFIED)

    effects = {f.effect for f in kept}
    if ClauseEffect.covers in effects and ClauseEffect.excludes in effects:
        return _downgrade(analysis, kept, MISSING_CONFLICT)

    covered = outcome in (Outcome.appears_covered, Outcome.appears_covered_with_limits)
    if (covered and ClauseEffect.covers not in effects) or (
        outcome is Outcome.appears_not_covered and ClauseEffect.excludes not in effects
    ):
        return _downgrade(analysis, kept, MISSING_NO_SUPPORT)

    if outcome is Outcome.appears_covered and effects & _LIMITING:
        outcome = Outcome.appears_covered_with_limits
    return analysis.model_copy(update={"outcome": outcome, "findings": kept})
