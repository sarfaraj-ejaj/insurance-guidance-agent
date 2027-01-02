"""Every user-visible sentence of the expense check (Slice 10). Templates only.

Rules for this file (tests enforce them): no digits, no URLs, nothing about an amount that would be
paid. Only code fills the placeholders, with figures it calculated. The model writes none of this.
LEGAL PLACEHOLDER: the user or legal owner reviews this one file.
"""

from decimal import Decimal

from guidance_domain import (
    BillNoteCode,
    CategoryLimit,
    ExpenseAssessment,
    ExpenseCategory,
    ExpenseReason,
    LineResult,
    Outcome,
    SourceType,
    TextSource,
)

from guidance_reasoning.claim_wording import SCAN_NOTICE, UNREADABLE_PAGES_NOTICE

EXPENSE_WORDING_VERSION = "expense-wording-v1"

DISCLAIMER = (
    "This is guidance based on the documents you uploaded, not a claim decision. It checks kinds "
    "of expense only, not whether the treatment is covered. Amounts are arithmetic on your typed "
    "figures and your policy text. Your insurer decides the claim."
)

OUTCOMES: dict[Outcome, str] = {
    Outcome.appears_covered: (
        "Your policy text appears to cover this kind of expense. No specific limit for it was "
        "found in the text read. That does not mean there is none."
    ),
    Outcome.appears_covered_with_limits: (
        "Your policy text appears to state a limit on this kind of expense."
    ),
    Outcome.appears_not_covered: (
        "Your policy text appears to list this kind of expense as not payable."
    ),
    Outcome.cannot_determine: "I cannot tell from the text read.",
}

REASONS: dict[ExpenseReason, str] = {
    ExpenseReason.other_category: "This tool does not check expenses listed as other.",
    ExpenseReason.no_clause: "No clause about this kind of expense was found in the text read.",
    ExpenseReason.conflicting_clauses: (
        "Your documents appear to say different things about it. Read the quoted passages."
    ),
    ExpenseReason.unaccounted_clause: (
        "There is wording about this kind of expense that I could not account for, so check "
        "your policy document."
    ),
    ExpenseReason.unreadable_pages: (
        "Some pages could not be read, so something may be missing here."
    ),
    ExpenseReason.poor_scan: (
        "The only supporting text is from a part of your scan that was hard to read."
    ),
    ExpenseReason.conflicting_figures: (
        "The quoted passages state different figures, so no amount is worked out."
    ),
    ExpenseReason.conditions: "The clause has conditions, so no amount is worked out.",
    ExpenseReason.period_limit: (
        "The limit runs over a period or a lifetime, and earlier use is not known, so no amount "
        "is worked out."
    ),
    ExpenseReason.room_type: (
        "The limit is stated as a type of room, not a figure, so no amount is worked out."
    ),
    ExpenseReason.scanned_text: (
        "The clause was read from your scan, so no amount is worked out from it."
    ),
    ExpenseReason.sum_insured_unknown: (
        "The sum insured is not known from your documents, so no amount is worked out."
    ),
    ExpenseReason.figure_not_read: (
        "I could not read a single clear figure from the clause, so no amount is worked out."
    ),
    ExpenseReason.no_limit_stated: (
        "The quoted text appears to state no limit for this kind of expense."
    ),
    ExpenseReason.copay_omitted_deductible: (
        "No co-payment share is worked out, because your policy also mentions a deductible and "
        "the order in which the two apply is not known."
    ),
    ExpenseReason.proportionate_deduction_possible: (
        "Room charges are above their limit. Some policies then reduce other charges in "
        "proportion. This tool does not work that out."
    ),
}

NOTES: dict[BillNoteCode, str] = {
    BillNoteCode.copay: (
        "Your policy text appears to state a co-payment. It is quoted below. No line amount is "
        "changed by this note."
    ),
    BillNoteCode.deductible: (
        "Your policy text appears to state a deductible. It is quoted below. It is not "
        "subtracted from any line."
    ),
    BillNoteCode.sum_insured_exceeded: (
        "The total you typed is above the sum insured in your documents. Earlier claims may have "
        "reduced what is left. This tool does not work out what is left."
    ),
    BillNoteCode.proportionate_deduction: (
        "Room charges are above their limit. Some policies then reduce other charges in "
        "proportion. This tool does not work that out."
    ),
    BillNoteCode.unreadable_pages: UNREADABLE_PAGES_NOTICE,
    BillNoteCode.scanned_document: SCAN_NOTICE,
}

LIMIT_FIGURE = "Going by the clause quoted, the limit for this line comes to {limit}."
ABOVE_LIMIT = "{above} of this line is above that limit."
WITHIN_LIMIT = "This line is not above that limit."
CATEGORY_TOTAL = (
    "Your typed lines for this kind of expense add up to {total}. The limit stated for it per "
    "hospitalisation is {limit}."
)
CATEGORY_ABOVE = "{above} of that total is above the limit."
CATEGORY_WITHIN = "That total is not above the limit."
COPAY_PERCENT = "Your policy text appears to state a co-payment of {percent}%."
COPAY_AMOUNT = (
    "If the insurer accepts the rest of this line, the co-payment share on it comes to {amount}."
)
REGULATION_NOTE = (
    "Regulatory text is also quoted. This tool does not decide whether it or your policy applies."
)

ALL_TEMPLATES: tuple[str, ...] = (
    DISCLAIMER, *OUTCOMES.values(), *REASONS.values(), *NOTES.values(), LIMIT_FIGURE,
    ABOVE_LIMIT, WITHIN_LIMIT, CATEGORY_TOTAL, CATEGORY_ABOVE, CATEGORY_WITHIN, COPAY_PERCENT,
    COPAY_AMOUNT, REGULATION_NOTE,
)  # fmt: skip


def rupees(value: Decimal) -> str:
    """``₹1,23,456.50``; paise only when there are any."""
    whole, paise = f"{value:.2f}".split(".")
    head, tail = whole[:-3], whole[-3:]
    groups: list[str] = []
    while head:
        head, groups = head[:-2], [head[-2:], *groups]
    number = ",".join([*groups, tail])
    return f"₹{number}" if paise == "00" else f"₹{number}.{paise}"


def _percent(value: Decimal) -> str:
    text = f"{value:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _category_sentences(cap: CategoryLimit) -> list[str]:
    first = CATEGORY_TOTAL.format(total=rupees(cap.total), limit=rupees(cap.limit_amount))
    if not cap.above_limit:
        return [first, CATEGORY_WITHIN]
    return [first, CATEGORY_ABOVE.format(above=rupees(cap.above_limit))]


def _line_texts(line: LineResult, caps: list[CategoryLimit], regulation: set[str]) -> list[str]:
    texts = [OUTCOMES[line.outcome], *(REASONS[code] for code in line.reason_codes)]
    if line.limit_amount is not None and line.above_limit is not None:
        texts.append(LIMIT_FIGURE.format(limit=rupees(line.limit_amount)))
        texts.append(
            ABOVE_LIMIT.format(above=rupees(line.above_limit)) if line.above_limit else WITHIN_LIMIT
        )
    for cap in caps:
        texts += _category_sentences(cap)
    if line.copay_percent is not None:
        texts.append(COPAY_PERCENT.format(percent=_percent(line.copay_percent)))
        if line.copay_amount is not None:
            texts.append(COPAY_AMOUNT.format(amount=rupees(line.copay_amount)))
    if regulation.intersection(line.citation_ids):
        texts.append(REGULATION_NOTE)
    return texts


def render_expense(assessment: ExpenseAssessment) -> ExpenseAssessment:
    """The assessment with its fixed sentences. Regulation citations must already be attached.

    A category's per-hospitalisation cap is told once, on that category's first line.
    """
    regulation = {c.id for c in assessment.citations if c.source_type is SourceType.regulation}
    shown: set[ExpenseCategory] = set()
    lines: list[LineResult] = []
    for line in assessment.lines:
        caps = [
            c
            for c in assessment.category_limits
            if c.category is line.category and line.category not in shown
        ]
        shown.add(line.category)
        lines.append(line.model_copy(update={"texts": _line_texts(line, caps, regulation)}))

    notes = [n.model_copy(update={"text": NOTES[n.code]}) for n in assessment.bill_notes]
    notices = list(assessment.notices)
    codes = {n.code for n in notes}
    if BillNoteCode.unreadable_pages in codes:
        notices.append(UNREADABLE_PAGES_NOTICE)
    scan_reasons = {ExpenseReason.scanned_text, ExpenseReason.poor_scan}
    if (
        BillNoteCode.scanned_document in codes
        or any(c.read_by is TextSource.ocr for c in assessment.citations)
        or any(scan_reasons.intersection(line.reason_codes) for line in assessment.lines)
    ):
        notices.append(SCAN_NOTICE)
    return assessment.model_copy(
        update={
            "lines": lines,
            "bill_notes": notes,
            "notices": list(dict.fromkeys(notices)),
            "disclaimer": DISCLAIMER,
        }
    )
