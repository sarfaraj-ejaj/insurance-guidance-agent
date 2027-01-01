"""Extra checks for anything that cites regulation from the library (Slice 9, D4/D5/D9).

These run beside ``check_answer`` / ``check_claim_plan``, never instead of them. Pure: what is
withdrawn or has an amendment pending is passed in. Violation details name claim numbers,
citation ids and item codes, never text.
"""

import calendar
import re
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from guidance_domain import Answer, Basis, ChecklistItem, Citation, Passage, SourceType

from guidance_safety.answer_check import Violation, has_notice

FIGURE_NOT_IN_QUOTE = "figure_not_in_quote"
REGULATION_CITATION_INCOMPLETE = "regulation_citation_incomplete"
VERSION_NOT_IN_FORCE = "version_not_in_force"
MISSING_VERSION_LABEL = "missing_version_label"
VERSION_CHANGE_NOT_STATED = "version_change_not_stated"
WITHDRAWN_SOURCE_CITED = "withdrawn_source_cited"
AMENDMENT_PENDING_CITED = "amendment_pending_cited"
MIXED_VERSIONS = "mixed_versions"
COMPUTED_FROM_REGULATION = "computed_from_regulation"

LIBRARY_VIOLATION_CODES: tuple[str, ...] = (
    FIGURE_NOT_IN_QUOTE,
    REGULATION_CITATION_INCOMPLETE,
    VERSION_NOT_IN_FORCE,
    MISSING_VERSION_LABEL,
    VERSION_CHANGE_NOT_STATED,
    WITHDRAWN_SOURCE_CITED,
    AMENDMENT_PENDING_CITED,
    MIXED_VERSIONS,
    COMPUTED_FROM_REGULATION,
)


@dataclass(frozen=True)
class LibraryViolation(Violation):
    claim_index: int | None = None  # the answer claim to drop, when one claim is at fault


# --- figures ----------------------------------------------------------------------------------

_ONES = [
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
_TENS = ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_SMALL = {w: i for i, w in enumerate(_ONES)} | {w: (i + 2) * 10 for i, w in enumerate(_TENS)}
_ORDINAL_WORDS = [
    "first",
    "second",
    "third",
    "fourth",
    "fifth",
    "sixth",
    "seventh",
    "eighth",
    "ninth",
    "tenth",
    "eleventh",
    "twelfth",
    "thirteenth",
    "fourteenth",
    "fifteenth",
    "sixteenth",
    "seventeenth",
    "eighteenth",
    "nineteenth",
]
_ORDINALS = {w: i + 1 for i, w in enumerate(_ORDINAL_WORDS)} | {
    w[:-1] + "ieth": (i + 2) * 10 for i, w in enumerate(_TENS)
}
_SCALES = {
    "hundred": 100, "thousand": 1_000, "lakh": 100_000, "lakhs": 100_000, "lac": 100_000,
    "lacs": 100_000, "million": 1_000_000, "crore": 10_000_000, "crores": 10_000_000,
    "billion": 1_000_000_000, "dozen": 12,
}  # fmt: skip
_UNITS = {
    w: unit
    for unit, words in {
        "minutes": "minute minutes mins",
        "hours": "hour hours hr hrs",
        "days": "day days",
        "weeks": "week weeks",
        "fortnights": "fortnight fortnights",
        "months": "month months",
        "years": "year years",
        "%": "% percent",
        "inr": "₹ rs inr rupee rupees",
        "times": "times",
    }.items()
    for w in words.split()
}
_CURRENCY = frozenset(w for w, u in _UNITS.items() if u == "inr")
_TOKEN = re.compile(r"\d+(?:\.\d+)?|[^\W\d_]+|[₹%()]")

_Figure = tuple[Decimal, str | None]


def _tokens(text: str) -> list[str]:
    t = unicodedata.normalize("NFKC", text).casefold()
    return _TOKEN.findall(re.sub(r"(?<=\d),(?=\d)", "", t))


def _at(tokens: list[str], i: int) -> str:
    return tokens[i] if 0 <= i < len(tokens) else ""


def _unit(tokens: list[str], i: int) -> str | None:
    prefix = ""
    while _at(tokens, i) in ("calendar", "clear", "working", "business"):
        if tokens[i] in ("working", "business"):
            prefix = "working "
        i += 1
    if _at(tokens, i) == "per" and _at(tokens, i + 1) == "cent":
        return "%"
    unit = _UNITS.get(_at(tokens, i))
    return prefix + unit if unit else None


def _number(tokens: list[str], i: int) -> tuple[Decimal, int] | None:
    """A number starting at ``i`` (digits or words, with lakh, crore and so on) and its end."""
    word = tokens[i]
    if word[0].isdecimal():
        value, end = Decimal(word), i + 1
        if _at(tokens, end) in ("st", "nd", "rd", "th"):
            end += 1
    elif word in ("twice", "thrice"):
        return Decimal(2 if word == "twice" else 3), i + 1
    elif word in _SMALL:
        value, end = Decimal(_SMALL[word]), i + 1
        if word in _TENS:
            unit_word = _at(tokens, end)
            units = _SMALL.get(unit_word, _ORDINALS.get(unit_word, 0))
            if 1 <= units <= 9:
                value, end = value + units, end + 1
    elif word in _ORDINALS and _unit(tokens, i + 1):
        return Decimal(_ORDINALS[word]), i + 1
    elif word in _SCALES:
        value, end = Decimal(1), i
    elif word in ("a", "an") and _at(tokens, i + 1) in _SCALES:
        value, end = Decimal(1), i + 1
    elif word in ("a", "an", "half"):
        end = i + 1
        if word == "half" and _at(tokens, end) in ("a", "an"):
            end += 1
        unit = _unit(tokens, end)
        if unit is None or unit == "inr" or _at(tokens, end + 1) == "care":  # "a day care"
            return None
        return Decimal("0.5" if word == "half" else "1"), end
    else:
        return None
    while _at(tokens, end) in _SCALES:
        value *= _SCALES[tokens[end]]
        end += 1
        if _at(tokens, end) == "and":
            end += 1
        if end < len(tokens) and (tokens[end] in _SMALL or tokens[end][0].isdecimal()):
            rest = _number(tokens, end)
            if rest and rest[0] < value:
                return value + rest[0], rest[1]
    return value, end


def _figures(text: str) -> list[_Figure]:
    tokens = _tokens(text)
    out: list[_Figure] = []
    i = 0
    while i < len(tokens):
        found = _number(tokens, i)
        if found is None:
            if _UNITS.get(tokens[i]) == "fortnights":
                out.append((Decimal(1), "fortnights"))
            i += 1
            continue
        value, end = found
        if _at(tokens, end) == "(" and end + 1 < len(tokens):  # "fourteen (14) days"
            again = _number(tokens, end + 1)
            if again and again[0] == value and _at(tokens, again[1]) == ")":
                end = again[1] + 1
        unit = "inr" if _at(tokens, i - 1) in _CURRENCY else _unit(tokens, end)
        if not (tokens[i] == "one" and end == i + 1 and unit is None):  # "one of the ..."
            out.append((value, unit))
        unit_is_word = unit is not None and _UNITS.get(_at(tokens, end)) == unit
        i = max(end + 1 if unit_is_word else end, i + 1)
    return out


def figures_not_in_quote(text: str, *quotes: str) -> int:
    """How many figures or periods in ``text`` none of the ``quotes`` states.

    A figure with a unit needs the same number with the same unit; a bare one needs the number.
    Spelled-out and digit forms are equal; "working days" and "days" are not.
    """
    have = {figure for quote in quotes for figure in _figures(quote)}
    values = {value for value, _ in have}
    return sum(
        value not in values if unit is None else (value, unit) not in have
        for value, unit in _figures(text)
    )


# --- citations --------------------------------------------------------------------------------


def _incomplete(c: Citation) -> bool:
    return not c.version or c.effective_from is None or not c.clause_ref or c.page is None


def _changed(c: Citation, today: date) -> bool:
    return c.effective_to is not None and c.effective_to <= today


def _mixed(citations: Sequence[Citation], passages: Sequence[Passage]) -> list[LibraryViolation]:
    document_of = {p.id: p.source_id for p in passages}
    versions: dict[str, set[str]] = {}
    for c in citations:
        document = document_of.get(c.passage_id or "") or c.document_id
        if document and c.version:
            versions.setdefault(document, set()).add(c.version)
    return [
        LibraryViolation(MIXED_VERSIONS, f"document {document}: two versions cited")
        for document, seen in versions.items()
        if len(seen) > 1
    ]


def check_library_answer(
    answer: Answer,
    passages: Sequence[Passage],
    *,
    today: date,
    as_of: date | None,
    change_note: str | None = None,
    notices: Sequence[str] = (),
    withdrawn_version_ids: Collection[str] = (),
    amendment_pending_ids: Collection[str] = (),
) -> list[LibraryViolation]:
    """``as_of`` is the date the answer is about; ``None`` (unknown) allows no regulation.

    ``change_note`` is the expected "has changed since" wording. It is required when a cited
    version has ended, and must appear in the answer or in ``notices``.
    """
    scanned = {p.id for p in passages if p.source_type is SourceType.regulation}
    cites = {
        c.id: c
        for c in answer.citations
        if c.source_type is SourceType.regulation or c.passage_id in scanned
    }
    out: list[LibraryViolation] = []
    for i, claim in enumerate(answer.claims):
        cited = [cites[cid] for cid in claim.citation_ids if cid in cites]
        if claim.basis is not Basis.regulation_says and not cited:
            continue
        if figures_not_in_quote(claim.text, *(c.quote for c in cited)):
            detail = f"claim {i} has a figure its quote lacks"
            out.append(LibraryViolation(FIGURE_NOT_IN_QUOTE, detail, i))

    shown = [answer.disclaimer, *answer.next_steps, *answer.assumptions, *notices]
    shown += [c.text for c in answer.claims]
    for c in cites.values():

        def add(code: str, what: str, cid: str = c.id) -> None:
            out.append(LibraryViolation(code, f"citation {cid}: {what}"))

        if _incomplete(c):
            add(REGULATION_CITATION_INCOMPLETE, "version, start date, clause or page unknown")
        if as_of is None or (
            (c.effective_from is not None and as_of < c.effective_from)
            or (c.effective_to is not None and as_of >= c.effective_to)
        ):
            add(VERSION_NOT_IN_FORCE, "not in force on the as-of date")
        if _changed(c, today) and not has_notice(change_note, shown):
            add(VERSION_CHANGE_NOT_STATED, "version has ended and this is not said")
        if c.version in withdrawn_version_ids:
            add(WITHDRAWN_SOURCE_CITED, "withdrawn version")
        if c.passage_id in amendment_pending_ids:
            add(AMENDMENT_PENDING_CITED, "amendment pending")
    return out + _mixed(list(cites.values()), passages)


def _labelled(c: Citation, shown: Sequence[str]) -> bool:
    start = c.effective_from
    if start is None:
        return False
    dated = f"in force from {start.day} {calendar.month_name[start.month]} {start.year}"
    return has_notice(dated, shown) and (not c.reference_no or has_notice(c.reference_no, shown))


def check_library_items(
    items: Sequence[ChecklistItem],
    shown: Mapping[str, Sequence[str]],
    *,
    today: date,
    passages: Sequence[Passage] = (),
    change_note: str | None = None,
    withdrawn_notice: str | None = None,
    withdrawn_version_ids: Collection[str] = (),
    amendment_pending_ids: Collection[str] = (),
) -> list[LibraryViolation]:
    """Checks on the ``regulation_says`` items of a checklist.

    ``shown`` maps item code to the strings the user sees for it. A withdrawn version is allowed
    only when ``withdrawn_notice`` is among them (a stored checklist read back later); leave it
    ``None`` while building a new one.
    """
    out: list[LibraryViolation] = []
    cites: list[Citation] = []
    for item in items:
        c = item.citation
        if item.basis is not Basis.regulation_says or c is None:
            continue
        cites.append(c)
        texts = shown.get(item.item_code, ())

        def add(code: str, what: str, item_code: str = item.item_code) -> None:
            out.append(LibraryViolation(code, f"{item_code}: {what}"))

        if _incomplete(c):
            add(REGULATION_CITATION_INCOMPLETE, "version, start date, clause or page unknown")
        if not _labelled(c, texts):
            add(MISSING_VERSION_LABEL, "version label not shown")
        if item.rule is not None or item.due_date is not None:
            add(COMPUTED_FROM_REGULATION, "rule or due date on a regulation item")
        if _changed(c, today) and not has_notice(change_note, texts):
            add(VERSION_CHANGE_NOT_STATED, "version has ended and this is not said")
        if c.version in withdrawn_version_ids and not has_notice(withdrawn_notice, texts):
            add(WITHDRAWN_SOURCE_CITED, "withdrawn version")
        if c.passage_id in amendment_pending_ids:
            add(AMENDMENT_PENDING_CITED, "amendment pending")
    return out + _mixed(cites, passages)
