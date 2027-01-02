"""Check of a rendered expense assessment (Slice 10).

Runs over every string that is not a verbatim quote. Quotes are the policy's or the regulation's
own words: they must be verbatim in their passage, and only get the narrow promise and injection
check of claim checklists. Violation details name positions and ids, never text or amounts.
"""

import re
from collections.abc import Sequence
from decimal import Decimal

from guidance_domain import (
    BillNoteCode,
    ExpenseAssessment,
    ExpenseReason,
    Outcome,
    Passage,
    SourceType,
    TextSource,
)

from guidance_safety.answer_check import (
    BANNED_CONCLUSION,
    MISSING_SCAN_NOTICE,
    QUOTE_NOT_FOUND,
    SOURCE_TYPE_MISMATCH,
    Violation,
    has_notice,
)
from guidance_safety.banned import flatten, normalize
from guidance_safety.claim_check import (
    INJECTED_INSTRUCTION,
    PROMISED_OUTCOME,
    TEMPLATE_PHONE,
    TEMPLATE_URL,
    _check_quote,
    _check_text,
    _view,
)
from guidance_safety.coverage_check import _LIMITS_SENTENCE
from guidance_safety.library_check import _figures

PAYMENT_WORDING = "payment_wording"
OUTCOME_WITHOUT_QUOTE = "outcome_without_quote"
FIGURE_WITHOUT_CALCULATION = "figure_without_calculation"
MISSING_DISCLAIMER = "missing_disclaimer"

EXPENSE_VIOLATION_CODES: tuple[str, ...] = (
    BANNED_CONCLUSION,
    PROMISED_OUTCOME,
    PAYMENT_WORDING,
    INJECTED_INSTRUCTION,
    TEMPLATE_URL,
    QUOTE_NOT_FOUND,
    SOURCE_TYPE_MISMATCH,
    OUTCOME_WITHOUT_QUOTE,
    FIGURE_WITHOUT_CALCULATION,
    MISSING_DISCLAIMER,
    MISSING_SCAN_NOTICE,
)

_STATES = r"(?:payable|admissible|eligible|approved|reimbursable)"
# No negation exemption: the screen has no reason to name such an amount at all.
_PAYMENT = re.compile(
    rf"\b{_STATES}\s+amounts?\b|\bamounts?\s+(?:is\s+|are\s+)?{_STATES}\b"
    r"|\byou\s*(?:will|'ll)\s+get\b|\bclaimable\b"
)
# "Read from your scan" in some form; "pages of your scan could not be read" does not count.
_SCAN_SENTENCE = re.compile(r"\bfrom (?:your|a|the) scan")
_POLICY_NOTES = {BillNoteCode.copay, BillNoteCode.deductible}
_SCAN_REASONS = {ExpenseReason.scanned_text, ExpenseReason.poor_scan}


def _wording(where: str, text: str) -> list[Violation]:
    # Rupee figures look like phone numbers; they are checked against the calculation instead.
    out = [v for v in _check_text(where, "text", text, template=False) if v.code != TEMPLATE_PHONE]
    if _PAYMENT.search(flatten(normalize(_view(text)))):
        out.append(Violation(PAYMENT_WORDING, f"{where}: wording about an amount to be paid"))
    return out


def _unrecorded(where: str, text: str, allowed: set[Decimal]) -> list[Violation]:
    if any(unit == "inr" and value not in allowed for value, unit in _figures(_view(text))):
        return [Violation(FIGURE_WITHOUT_CALCULATION, f"{where}: rupee figure not calculated")]
    return []


def check_expense_assessment(
    assessment: ExpenseAssessment, passages: Sequence[Passage]
) -> list[Violation]:
    """``passages``: every cited passage, policy and regulation. Any violation fails the request."""
    by_id = {p.id: p for p in passages}
    out: list[Violation] = []

    scanned = any(n.code is BillNoteCode.scanned_document for n in assessment.bill_notes) or any(
        _SCAN_REASONS & set(line.reason_codes) for line in assessment.lines
    )
    policy_ids: set[str] = set()
    for c in assessment.citations:
        where = f"citation {c.id}"
        passage = by_id.get(c.passage_id or "")
        if passage is None or not has_notice(c.quote, [passage.text]):
            out.append(Violation(QUOTE_NOT_FOUND, f"{where}: quote is not in its passage"))
        elif passage.source_type is not c.source_type:
            out.append(Violation(SOURCE_TYPE_MISMATCH, f"{where}: wrong source type"))
        elif c.source_type is not SourceType.regulation:
            policy_ids.add(c.id)
        scanned |= c.read_by is TextSource.ocr or (
            passage is not None and passage.text_source is TextSource.ocr
        )
        out += _check_quote(where, "quote", c.quote)
        for label in (c.publisher, c.reference_no, c.clause_ref, c.version):
            out += _wording(where, label or "")

    total = sum((line.amount for line in assessment.lines), Decimal(0))
    every = {total}
    for limit in assessment.category_limits:
        every |= {limit.total, limit.limit_amount, limit.above_limit}
        if not policy_ids & set(limit.citation_ids):
            where = f"category limit {limit.category}"
            out.append(Violation(OUTCOME_WITHOUT_QUOTE, f"{where}: no policy quote"))

    for line in assessment.lines:
        where = f"line {line.index}"
        if line.outcome is not Outcome.cannot_determine and not policy_ids & set(line.citation_ids):
            out.append(Violation(OUTCOME_WITHOUT_QUOTE, f"{where}: no policy quote"))
        amounts = (line.amount, line.limit_amount, line.above_limit, line.copay_amount)
        allowed = {a for a in amounts if a is not None}
        if line.limit_amount is not None and line.days:
            allowed.add(line.limit_amount / line.days)  # the cap a day
        every |= allowed
        for limit in assessment.category_limits:
            if limit.category is line.category:
                allowed |= {limit.total, limit.limit_amount, limit.above_limit}
        for text in line.texts:
            out += _wording(where, text) + _unrecorded(where, text, allowed)

    for note in assessment.bill_notes:
        where = f"bill note {note.code}"
        if note.code in _POLICY_NOTES and not policy_ids & set(note.citation_ids):
            out.append(Violation(OUTCOME_WITHOUT_QUOTE, f"{where}: no policy quote"))
        out += _wording(where, note.text) + _unrecorded(where, note.text, every)

    for where, text in [("disclaimer", assessment.disclaimer)] + [
        (f"notice {i}", n) for i, n in enumerate(assessment.notices)
    ]:
        out += _wording(where, text) + _unrecorded(where, text, set())

    if not _LIMITS_SENTENCE.search(flatten(normalize(assessment.disclaimer))):
        out.append(Violation(MISSING_DISCLAIMER, "assessment: no disclaimer"))
    shown = [*assessment.notices, *(n.text for n in assessment.bill_notes)]
    if scanned and not any(_SCAN_SENTENCE.search(normalize(t)) for t in shown):
        out.append(Violation(MISSING_SCAN_NOTICE, "assessment: scan text without the scan notice"))
    return out
