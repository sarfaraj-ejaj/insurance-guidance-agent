"""Strict deadline parsing from a verified quote, and due-date arithmetic (Slice 5, D5).

``parse_deadline`` returns a rule only when the quote holds exactly one number, one unit, one
relation and one anchor, in the shape "<number> <unit> <relation> ... <anchor>". Everything else
(two numbers, working days, "whichever", two anchors, unknown anchor, unicode digits) gives
``None``.
Wrong is worse than none: when unsure, return ``None``.
"""

import calendar
import re
import unicodedata
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict

from guidance_reasoning.dates import waiting_period_end

_MAX = {"hours": 720, "days": 3650, "months": 120}


class DeadlineRule(BaseModel):
    model_config = ConfigDict(frozen=True)

    amount: int
    unit: Literal["hours", "days", "months"]
    relation: Literal["before", "after"]
    anchor: Literal["admission", "discharge", "event"]


_ONES = {
    w: i
    for i, w in enumerate(
        [
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
            "seventeen",
            "eighteen",
            "nineteen",
        ]
    )
}
_TENS = {
    w: (i + 2) * 10
    for i, w in enumerate(
        ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
    )
}
_BIG = {"hundred", "thousand", "lakh", "lakhs", "crore", "million", "billion", "dozen"}
_UNIT_WORDS = {
    "hour": "hours", "hours": "hours", "hr": "hours", "hrs": "hours",
    "day": "days", "days": "days", "month": "months", "months": "months",
}  # fmt: skip
_OTHER_UNITS = {"minute", "minutes", "min", "mins", "week", "weeks", "year", "years", "fortnight"}
_DISQUALIFIERS = {
    "working", "business", "banking", "holiday", "holidays", "weekday", "weekdays", "whichever",
    "except", "unless", "however", "excluding", "notwithstanding", "provided", "later", "earlier",
    "greater", "lesser", "longer", "shorter", "or",
}  # fmt: skip
_ANCHORS = {
    "admission": "admission", "admitted": "admission", "hospitalisation": "admission",
    "hospitalization": "admission", "hospitalised": "admission", "hospitalized": "admission",
    "discharge": "discharge", "discharged": "discharge",
    "occurrence": "event", "occurred": "event", "loss": "event",
}  # fmt: skip
_BEFORE_NUMBER = {"before", "prior", "after", "following", "since", "ahead", "advance"}
_BEFORE = ("before", "prior to", "in advance of", "ahead of")
_AFTER = ("after", "from", "following", "since", "subsequent to", "of")
_FILLER = {
    "the", "your", "date", "day", "time", "of", "on", "which", "when", "his", "her", "insured",
    "patient", "planned", "scheduled", "proposed", "emergency", "actual", "an", "a", "first",
    "any", "such", "that", "is", "being", "are", "was", "has", "been", "person", "insured's",
    "policyholder", "treatment", "hospital",
}  # fmt: skip
_TOKEN = re.compile(r"[a-z]+(?:'[a-z]+)?|\d+|[()]|[^\sa-z\d()]", re.ASCII)
_NEGATIVE = re.compile(r"(?<![\w])[-−–]\s?\d")


def _tokens(quote: str) -> list[str] | None:
    if not isinstance(quote, str) or not quote.strip() or len(quote) > 1200:
        return None
    if any(c.isdecimal() and not c.isascii() for c in quote):
        return None  # unicode digits are never guessed at
    text = unicodedata.normalize("NFKC", quote).casefold()
    if _NEGATIVE.search(text):
        return None
    text = text.replace("-", " ").replace("’", "'")
    return _TOKEN.findall(text)


def _numbers(tokens: list[str]) -> list[tuple[int, int, int]] | None:
    """Number occurrences as (start, end_exclusive, value); ``None`` on anything bigger than 99."""
    out: list[tuple[int, int, int]] = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t in _BIG:
            return None
        value: int | None = None
        end = i + 1
        if t.isdigit():
            value = int(t)
        elif t in _TENS:
            value = _TENS[t]
            if end < len(tokens) and tokens[end] in _ONES and 1 <= _ONES[tokens[end]] <= 9:
                value += _ONES[tokens[end]]
                end += 1
        elif t in _ONES:
            value = _ONES[t]
        if value is None:
            i += 1
            continue
        # "thirty (30)" / "30 (thirty)": a parenthesised repeat of the same value is one number
        if end + 2 < len(tokens) and tokens[end] == "(":
            j = end + 1
            inner: int | None = None
            if tokens[j].isdigit():
                inner, j2 = int(tokens[j]), j + 1
            else:
                sub = _numbers(tokens[j : j + 2])
                inner, j2 = (sub[0][2], j + sub[0][1]) if sub and sub[0][0] == 0 else (None, j)
            if inner is not None and inner == value and j2 < len(tokens) and tokens[j2] == ")":
                end = j2 + 1
        out.append((i, end, value))
        i = end
    return out


def parse_deadline(quote: str) -> DeadlineRule | None:
    """Rule from a verified quote, or ``None`` unless exactly one rule is unambiguous."""
    tokens = _tokens(quote)
    if tokens is None:
        return None
    words = set(tokens)
    if words & _DISQUALIFIERS or words & _OTHER_UNITS:
        return None
    nums = _numbers(tokens)
    if nums is None or len(nums) != 1:
        return None
    start, end, amount = nums[0]
    if amount <= 0 or set(tokens[:start]) & _BEFORE_NUMBER:
        return None  # a relation word ahead of the number reverses the usual reading
    # unit directly after the number (optionally "calendar")
    pos = end
    if pos < len(tokens) and tokens[pos] == "calendar":
        pos += 1
    if pos >= len(tokens) or tokens[pos] not in _UNIT_WORDS:
        return None
    unit = _UNIT_WORDS[tokens[pos]]
    if amount > _MAX[unit]:
        return None
    rest = tokens[pos + 1 :]
    # exactly one anchor word in the whole quote
    anchor_hits = [t for t in tokens if t in _ANCHORS]
    if len(anchor_hits) != 1:
        return None
    anchor = _ANCHORS[anchor_hits[0]]
    # no second unit word anywhere (the filler "day of"/"date of" is the only allowed repeat)
    unit_hits = [i for i, t in enumerate(tokens) if t in _UNIT_WORDS]
    if len(unit_hits) != 1 and not _only_day_fillers(tokens, unit_hits, pos):
        return None
    # relation phrase must start the remainder, then fillers, then the anchor word
    relation: Literal["before", "after"] | None = None
    k = 0
    for phrase in _BEFORE:
        n = len(phrase.split())
        if rest[:n] == phrase.split():
            relation, k = "before", n
            break
    if relation is None:
        for phrase in _AFTER:
            n = len(phrase.split())
            if rest[:n] == phrase.split():
                relation, k = "after", n
                break
    if relation is None:
        return None
    tail = rest[k:]
    j = 0
    while j < len(tail) and tail[j] in _FILLER:
        j += 1
    if j >= len(tail) or tail[j] not in _ANCHORS:
        return None
    return DeadlineRule(
        amount=amount,
        unit=unit,  # type: ignore[arg-type]
        relation=relation,
        anchor=anchor,  # type: ignore[arg-type]
    )


def _only_day_fillers(tokens: list[str], unit_hits: list[int], unit_pos: int) -> bool:
    """Allow "the day of discharge" style repeats: extra ``day`` tokens followed by of/on/when."""
    for i in unit_hits:
        if i == unit_pos:
            continue
        if tokens[i] != "day" or i + 1 >= len(tokens) or tokens[i + 1] not in {"of", "on", "when"}:
            return False
    return True


def _shift_months(start: date, months: int) -> date | None:
    index = start.year * 12 + (start.month - 1) + months
    year, month = divmod(index, 12)
    month += 1
    if not 1900 <= year <= 2200:
        return None
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def compute_due_date(
    rule: DeadlineRule | None,
    *,
    admission: date | None,
    discharge: date | None,
    event: date | None,
) -> date | None:
    """Date the period ends, from a user-typed anchor date. Days and months only; else ``None``."""
    if rule is None or rule.unit == "hours" or rule.amount <= 0:
        return None
    base = {"admission": admission, "discharge": discharge, "event": event}[rule.anchor]
    if not isinstance(base, date):
        return None
    try:
        if rule.relation == "after":
            if rule.unit == "days":
                return waiting_period_end(base, days=rule.amount)
            return waiting_period_end(base, months=rule.amount)
        if rule.unit == "days":
            return base - timedelta(days=rule.amount)
        return _shift_months(base, -rule.amount)
    except (ValueError, OverflowError):
        return None
