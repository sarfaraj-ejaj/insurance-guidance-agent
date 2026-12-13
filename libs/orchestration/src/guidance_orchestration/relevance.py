"""Relevance guard: do the retrieved passages cover the line of business the question names?

The citation check proves quotes are verbatim, not that the passage is on topic. A question that
names a line of business (motor, health, life) must be supported by at least one retrieved
passage that either is tagged with that line of business or mentions one of its terms. If the
question names a line and nothing supports it, the caller abstains instead of answering from
passages about something else. Questions that name no line are not judged here: the compose
prompt's ``answerable`` flag decides. Deliberately small and conservative.
"""

import re

from guidance_domain import LineOfBusiness, Passage

_TERMS: dict[LineOfBusiness, tuple[str, ...]] = {
    LineOfBusiness.motor: (
        r"motor",
        r"cars?",
        r"vehicles?",
        r"bikes?",
        r"two-?\s?wheelers?",
        r"scooters?",
        r"third[- ]party liability",
        r"own damage",
    ),
    LineOfBusiness.health: (
        r"health",
        r"hospital\w*",
        r"mediclaim",
        r"medical",
        r"in-?patient",
    ),
    LineOfBusiness.life: (
        r"life (?:insurance|cover|policy)",
        r"term (?:insurance|plan)",
        r"endowment",
        r"maturity benefit",
    ),
}
_PATTERNS = {lob: re.compile(r"\b(?:" + "|".join(t) + r")\b", re.I) for lob, t in _TERMS.items()}


def question_lines(question: str) -> set[LineOfBusiness]:
    return {lob for lob, pat in _PATTERNS.items() if pat.search(question)}


def passages_support_question(question: str, passages: list[Passage]) -> bool:
    """False only when the question names a line of business no passage supports."""
    for lob in question_lines(question):
        pat = _PATTERNS[lob]
        if not any(
            p.line_of_business is lob or pat.search(f"{p.title} {p.section or ''} {p.text}")
            for p in passages
        ):
            return False
    return True
