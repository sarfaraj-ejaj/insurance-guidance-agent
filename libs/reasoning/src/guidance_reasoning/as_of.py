"""Which date picks the version of a regulation (Slice 9, D5). Pure; ``None`` whenever unsure."""

import re
from datetime import date

from guidance_domain import TemporalBasis

from guidance_reasoning.dates import parse_date

_ORDINAL_OF = re.compile(r"\b(\d{1,2}(?:st|nd|rd|th)?)\s+of\s+(?=[A-Za-z])", re.IGNORECASE)
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_FULL_DATE = re.compile(
    r"(?<![\w/.-])(?:"
    r"\d{4}-\d{1,2}-\d{1,2}"
    r"|\d{1,2}([/.-])\d{1,2}\1\d{4}"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?[\s.-]*{_MONTH}\b\.?[\s,.-]+\d{{4}}"
    rf"|{_MONTH}\b\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\s*,?\s+\d{{4}}"
    r")(?![\w/-])",
    re.IGNORECASE,
)


def as_of_for(
    basis: TemporalBasis, event_date: date | None, admission_date: date | None, today: date
) -> date | None:
    """Date whose version applies; ``None``: cannot determine, so cite nothing of this basis."""
    if basis is TemporalBasis.current:
        return today
    return event_date or admission_date


def question_as_of(question: str, today: date) -> date | None:
    """As-of date of a public question: the one past date it states, else ``today``.

    ``None`` means the question has two different past dates, or a date that does not exist.
    The caller must then cite no regulation. Never pass that ``None`` to ``Filters.as_of``,
    where ``None`` means today.
    """
    past: set[date] = set()
    for match in _FULL_DATE.finditer(_ORDINAL_OF.sub(r"\1 ", question)):
        found = parse_date(match[0])
        if found is None:
            return None
        if found < today:
            past.add(found)
    if len(past) > 1:
        return None
    return past.pop() if past else today
