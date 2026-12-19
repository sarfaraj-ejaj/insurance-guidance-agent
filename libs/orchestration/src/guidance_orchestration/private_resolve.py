"""Code-side decisions for the private flow: relevance, effect repair, outcome and waiting period.

The model only proposes clauses. Here code decides which of them are about the question, whether a
"limits" clause was mislabelled as an exclusion, what outcome the surviving clauses support and
whether a waiting period has been served. Pure functions, no I/O, no logging.
"""

import re
from dataclasses import dataclass, field
from datetime import date

from guidance_domain import Outcome, TextSource
from guidance_reasoning import (
    ClauseEffect,
    ClauseFinding,
    parse_date,
    waiting_period_end,
    waiting_period_served,
)

_DURATION = re.compile(r"\b(\d{1,3})\s*(day|days|month|months|year|years)\b", re.I)
_WORD = re.compile(r"[a-z]+", re.I)

# Words that carry no topic: a question and a clause sharing only these are not "about" the same
# thing. Digits are ignored by the tokenizer; number words are listed (amounts and dates never
# decide relevance).
_GENERIC = frozenset(
    re.split(
        r"\s+",
        """
    a an and any are as at be been by can could did do does for from get has have how i if in is
    it its me my of on or our pay paid payable policy the then there this to under was we were
    what when where which who will with would you your cover covered covers coverage claim claims
    insured insurer treatment treatments expenses expense cost costs stay day days one two three
    four five six seven eight nine ten hours hour per rs full company that also not no yes
    included include includes excluded excludes exclusion exclusions need needed
    """.strip(),
    )
)
_STEM = 6


def content_stems(text: str) -> set[str]:
    return {w.lower()[:_STEM] for w in _WORD.findall(text) if w.lower() not in _GENERIC}


def is_relevant(question: str, passage_text: str) -> bool:
    """Do the question and a passage share a topic word? A question with none keeps everything."""
    q = content_stems(question)
    return not q or bool(q & content_stems(passage_text))


_LIMITISH = re.compile(
    r"\b(?:limit\w*|up to|upto|above|cap(?:ped)?|per (?:day|year|policy)|co-?pay\w*|"
    r"co-?payment|sub-?limit\w*|%|percent)",
    re.I,
)
_HARD_EXCLUSION = re.compile(
    r"\b(?:excluded?|exclusions?|not covered|not payable|not (?:be )?paid|never covered|"
    r"no cover|not admissible|not eligible)\b",
    re.I,
)


def repair_effect(f: ClauseFinding) -> ClauseFinding:
    """A cap, sub-limit or co-payment is a limit, never an exclusion."""
    if (
        f.effect is ClauseEffect.excludes
        and _LIMITISH.search(f.quote)
        and not _HARD_EXCLUSION.search(f.quote)
    ):
        return f.model_copy(update={"effect": ClauseEffect.limits})
    return f


def duration(findings: list[ClauseFinding]) -> tuple[int | None, int | None]:
    """(days, months) from the first waiting-period quote; (None, None) if absent or ambiguous,
    or if ANY waiting-period quote was read from a scan (nothing is computed from those)."""
    if any(
        f.effect is ClauseEffect.waiting_period and f.read_by is TextSource.ocr for f in findings
    ):
        return None, None
    for f in findings:
        if f.effect is not ClauseEffect.waiting_period:
            continue
        found = {(int(n), u.lower().rstrip("s")) for n, u in _DURATION.findall(f.quote)}
        if len(found) != 1:
            return None, None
        n, unit = next(iter(found))
        if unit == "day":
            return n, None
        return None, n * (12 if unit == "year" else 1)
    return None, None


def question_date(question: str) -> date | None:
    """The one date stated in the question, or None (none, or several: never guess)."""
    words = [w.strip(".,;:?!()\"'") for w in question.split()]
    words = [w for w in words if w]
    found: set[date] = set()
    used: set[int] = set()
    for n in (4, 3, 2, 1):
        for i in range(len(words) - n + 1):
            span = set(range(i, i + n))
            if span & used:
                continue
            d = parse_date(" ".join(words[i : i + n]))
            if d is not None:
                found.add(d)
                used |= span
    return next(iter(found)) if len(found) == 1 else None


@dataclass(frozen=True)
class WaitingCalc:
    start: date
    as_of: date
    days: int | None
    months: int | None
    end: date
    served: bool


@dataclass(frozen=True)
class Resolution:
    outcome: Outcome
    missing: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    calc: WaitingCalc | None = None


MISSING_CONFLICT = "The documents contain conflicting clauses on this."
MISSING_DATE = "The date of the treatment, to apply the waiting period."
MISSING_START = "The policy start date, to apply the waiting period."
MISSING_PERIOD = "The length of the waiting period, stated clearly in the policy."
MISSING_COVER = "A clause that grants cover for this."
LIMIT_ASSUMPTION = "A limit clause on this item is taken to mean the item is otherwise covered."


def resolve(findings: list[ClauseFinding], *, as_of: date | None, start: date | None) -> Resolution:
    """Outcome the verified, relevant findings support. Conflicts and gaps give cannot_determine."""
    effects = {f.effect for f in findings}
    covers = ClauseEffect.covers in effects
    excludes = ClauseEffect.excludes in effects
    limits = ClauseEffect.limits in effects
    waits = ClauseEffect.waiting_period in effects
    if covers and excludes:
        return Resolution(Outcome.cannot_determine, [MISSING_CONFLICT])
    calc: WaitingCalc | None = None
    if waits:
        days, months = duration(findings)
        if days is None and months is None:
            return Resolution(Outcome.cannot_determine, [MISSING_PERIOD])
        if start is None:
            return Resolution(Outcome.cannot_determine, [MISSING_START])
        if as_of is None:
            return Resolution(Outcome.cannot_determine, [MISSING_DATE])
        end = waiting_period_end(start, days=days, months=months)
        served = waiting_period_served(start, as_of, days=days, months=months)
        if end is None or served is None:
            return Resolution(Outcome.cannot_determine, [MISSING_PERIOD])
        calc = WaitingCalc(start, as_of, days, months, end, served)
        if not served:
            return Resolution(Outcome.appears_not_covered, calc=calc)
    if excludes:
        return Resolution(Outcome.appears_not_covered, calc=calc)
    if covers:
        out = Outcome.appears_covered_with_limits if limits else Outcome.appears_covered
        return Resolution(out, calc=calc)
    if limits:
        return Resolution(
            Outcome.appears_covered_with_limits, assumptions=[LIMIT_ASSUMPTION], calc=calc
        )
    return Resolution(Outcome.cannot_determine, [MISSING_COVER], calc=calc)
