"""What one verified policy quote says about money (Slice 10). Pure code, no model.

A figure is returned only when the quote came from a text layer, has no condition word and holds
exactly one rule. Wrong is worse than none: when unsure there is no figure, only the reason.
"""

import re
import unicodedata
from decimal import Decimal
from typing import Literal, NamedTuple

from guidance_domain import (
    ExpenseReason,
    LimitBasis,
    LimitRule,
    PolicyTerm,
    TermKind,
    TextSource,
)
from pydantic import ValidationError

from guidance_reasoning.amounts import parse_inr_amount

# "mixed" is a cap and a co-payment in one quote; "none" says nothing about a line.
Nature = Literal["cover", "exclusion", "cap", "copay", "mixed", "no_limit", "none"]


class Reading(NamedTuple):
    nature: Nature
    rule: LimitRule | None = None
    reason: ExpenseReason | None = None  # why there is no usable figure


_NUMBER = r"\d+(?:,\d+)*(?:\.\d+)?"
_UNIT = r"(?:\s*(?:lakhs?|lacs?|crores?|cr)\b)?"
_MONEY = re.compile(
    rf"(?:(?:₹|\brs\.?|\binr)\s*{_NUMBER}{_UNIT}(?:\s*/-)?"
    rf"|(?<![\d.,]){_NUMBER}{_UNIT}\s*(?:/-|rupees\b))",
    re.ASCII,
)
_PERCENT = re.compile(rf"(?<![\d.,])({_NUMBER})\s*(?:%|per\s?cent\b)", re.ASCII)
_OF_SUM_INSURED = re.compile(r"\s*of\s+(?:(?:the|your)\s+)?(?:sum\s+insured|si)\b")
_UP_TO_SUM_INSURED = re.compile(
    r"\b(?:up\s?to|to the extent of)\s+(?:(?:the|your)\s+)?sum\s+insured\b"
)
_ENUMERATOR = re.compile(r"^\s*(?:\d{1,2}(?:\.\d{1,2})+\.?|\d{1,2}[.)]|\([a-z0-9]{1,3}\))\s+")
_COPAY = re.compile(r"\bco[\s-]?pay")
_NO_LIMIT = re.compile(
    r"\b(?:no|without(?: any)?)\s+(?:sub[\s-]?)?(?:limit|cap|capping|ceiling)\b"
    r"|\bat actuals?\b|\bactuals\b"
)
_LIMIT_WORDS = re.compile(
    r"\bup\s?to\b|\blimit|\bmaximum\b|\bcap(?:s|ped|ping)?\b|\brestricted\b|\bceiling\b"
    r"|\bnot exceeding\b|\bin excess of\b|\bper[\s-]day\b|\bsub[\s-]limit"
)
_ROOM_TYPE = re.compile(
    r"\bsingle\s+(?:\S+\s+){0,2}?room\b|\bprivate\s+(?:\S+\s+)?room\b|\btwin[\s-]sharing\b"
    r"|\bshared\s+(?:room|accommodation)\b|\bgeneral ward\b|\bdeluxe\b|\bsuite\b"
)
# Anything that makes a figure depend on who, where, when or which treatment.
_CONDITIONS = re.compile(
    r"\b(?:age|aged|ages|senior|zones?|city|cities|town|metro|network|unless|except|excluding|if"
    r"|provided|subject|depending|however|notwithstanding|where|when|only|tier|variant|option"
    r"|opted|chosen|silver|gold|platinum|higher|greater|first|after|before|until|waive[dr]?"
    r"|add[\s-]on|rider|optional|additional|extra|minimum|in case|other than|outside"
    r"|reimbursement|cashless|entry|joined|enrolled|pre[\s-]existing|treatments? (?:of|for)"
    r"|cataract|maternity|hernia|knee|joint|cancer|cardiac|dialysis|organ|ayush)\b"
    r"|\bplan [a-z0-9]\b"
)
_COPAY_CONDITIONS = re.compile(
    r"\b(?:treatments?|disease|illness|ailment|above|below|over|exceeding|beyond)\b"
)
_PERIOD = re.compile(
    r"\bpolicy (?:year|period)\b|\bper (?:year|annum|month)\b|\bannual|\b(?:in )?a year\b"
    r"|\blife\s?time\b|\b(?:per|each|every) (?:person per )?(?:illness|ailment|disease|eye)\b"
)
_PER_DAY = re.compile(r"\b(?:per|a|each|every)[\s-]day\b|/\s*day\b|\bdaily\b|\bper diem\b")
_PER_STAY = re.compile(
    r"\b(?:per|each|every|any one|for (?:a|one))\s+(?:hospitali[sz]ation|claim|admission)\b"
)
_PER_OTHER = re.compile(r"\bper (?!day\b|diem\b|cent\b|hospitali|claim\b|admission\b)[a-z]+")
_LOWER = re.compile(r"\bwhichever is (?:the )?(?:lower|less|lesser)\b|\b(?:lower|lesser) of\b")
_NUMBER_WORDS = re.compile(
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty"
    r"|fifty|sixty|seventy|eighty|ninety|hundred|thousand|lakhs?|lacs?|crores?|million|half|twice"
    r"|double)\b"
)
_MAX_LEN = 1200


def _normalise(quote: str) -> str:
    text = " ".join(unicodedata.normalize("NFKC", quote).casefold().split())
    return _ENUMERATOR.sub("", text)


def _nature(kind: TermKind, text: str) -> Nature:
    if kind in (TermKind.deductible, TermKind.proportionate_deduction):
        return "none"
    text = _UP_TO_SUM_INSURED.sub("", text)
    figure = bool(_MONEY.search(text) or _PERCENT.search(text))
    if kind is TermKind.copay or _COPAY.search(text):
        cap = _MONEY.search(text) or _PER_DAY.search(text) or _ROOM_TYPE.search(text)
        return "mixed" if cap else "copay"
    if _NO_LIMIT.search(text) and not figure and not _CONDITIONS.search(text):
        return "no_limit"
    limited = figure or bool(_LIMIT_WORDS.search(text) or _ROOM_TYPE.search(text))
    if kind is TermKind.exclusion:
        return "cap" if limited else "exclusion"
    if limited or _PERIOD.search(text) or _NO_LIMIT.search(text):
        return "cap"
    # A "limit" clause that only says "up to the sum insured" states no limit of its own.
    return "cover"


def _rule(text: str, nature: Nature) -> LimitRule | ExpenseReason:
    if _CONDITIONS.search(text) or (nature == "copay" and _COPAY_CONDITIONS.search(text)):
        return ExpenseReason.conditions
    if nature == "mixed":
        return ExpenseReason.figure_not_read
    if nature == "cap":
        if _PERIOD.search(text):
            return LimitRule(basis=LimitBasis.not_computable)
        if _ROOM_TYPE.search(text):
            return LimitRule(basis=LimitBasis.not_computable)

    amounts = [
        parse_inr_amount(re.sub(r"\s*rupees$", "", m[0]).strip()) for m in _MONEY.finditer(text)
    ]
    percents = list(_PERCENT.finditer(text))
    rest = _PERCENT.sub(" ", _MONEY.sub(" ", text))
    unread = ExpenseReason.figure_not_read
    if any(c.isdigit() for c in rest) or _NUMBER_WORDS.search(rest):
        return unread
    if len(amounts) > 1 or len(percents) > 1 or None in amounts:
        return unread
    flat = amounts[0] if amounts else None
    percent = Decimal(percents[0][1].replace(",", "")) if percents else None
    of_sum = bool(percents and _OF_SUM_INSURED.match(text, percents[0].end()))
    try:
        if nature == "copay":
            if flat is not None or percent is None or of_sum:
                return unread
            return LimitRule(percent_copay=percent)
        per_day, per_stay = bool(_PER_DAY.search(text)), bool(_PER_STAY.search(text))
        if per_day == per_stay or _PER_OTHER.search(text):
            return unread
        if percent is not None and not of_sum:
            return unread
        # Two figures need "whichever is lower", and that wording needs two figures.
        if (flat is not None and percent is not None) != bool(_LOWER.search(text)):
            return unread
        basis = LimitBasis.per_day if per_day else LimitBasis.per_hospitalisation
        return LimitRule(basis=basis, flat=flat, percent_of_sum_insured=percent)
    except ValidationError:
        return unread


def read_term(term: PolicyTerm) -> Reading:
    """The kind of statement the quote makes, and its figure or the reason there is none."""
    text = _normalise(term.quote)
    nature = _nature(term.kind, text)
    if nature not in ("cap", "copay", "mixed"):
        return Reading(nature)
    if term.read_by is TextSource.ocr:
        return Reading(nature, reason=ExpenseReason.scanned_text)
    if len(text) > _MAX_LEN or any(c.isdecimal() and not c.isascii() for c in term.quote):
        return Reading(nature, reason=ExpenseReason.figure_not_read)
    result = _rule(text, nature)
    if isinstance(result, ExpenseReason):
        return Reading(nature, reason=result)
    if result.basis is LimitBasis.not_computable:
        period = _PERIOD.search(text)
        reason = ExpenseReason.period_limit if period else ExpenseReason.room_type
        return Reading(nature, result, reason)
    return Reading(nature, result)


def parse_rule(term: PolicyTerm) -> LimitRule | None:
    """The one rule written in the quote, or ``None`` when it cannot be read with certainty."""
    return read_term(term).rule
