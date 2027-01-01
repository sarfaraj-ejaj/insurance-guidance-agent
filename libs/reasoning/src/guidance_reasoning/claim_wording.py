"""Every user-visible sentence of the claim checklist (Slice 5, D12). Templates only.

Rules for this file (tests enforce them): no digits, no URLs, no phone numbers, no outcome words
(approved, accepted, payable, eligible, paid, entitled, guaranteed, settled, covered). The model
never writes a sentence; a verbatim quote is the only free text and is flagged as such.
Placeholders are filled by code: ``{anchor}``, ``{date}``, ``{publisher}``, ``{reference}`` only.
LEGAL PLACEHOLDER: the user or legal owner reviews this one file.
"""

import calendar
from datetime import date

from guidance_domain import Basis, ChecklistItem, ItemCategory, TextSource
from pydantic import BaseModel, ConfigDict

WORDING_VERSION = "claims-wording-v3"

DISCLAIMER = (
    "Guidance only. This checklist is built from the documents you uploaded. "
    "Your insurer decides the claim."
)
CHECKLIST_NOTE = "This is not the full list. Your insurer may ask for more."
TICK_NOTE = "Ticks are your own tracking. They are not sent to your insurer."

CATEGORY_HEADINGS: dict[ItemCategory, str] = {
    ItemCategory.deadline: "Time limits stated in your policy",
    ItemCategory.document: "Documents your policy names",
    ItemCategory.step: "Steps your policy describes",
    ItemCategory.escalation: "If you are unhappy with the response",
    ItemCategory.general: "General information about claims (not from your policy)",
}

_LABELS: dict[str, str] = {
    "intimation_planned": "Telling your insurer before a planned admission",
    "intimation_emergency": "Telling your insurer after an emergency admission",
    "submission_window": "Sending in your claim documents",
    "preauth_required": "Pre-authorisation request",
    "cashless_network": "Network hospitals for cashless treatment",
    "grievance_insurer": "Complaint route at your insurer",
    "grievance_external": "Complaint route outside your insurer",
    "documents_required": "Documents your policy asks for",
    "doc_claim_form": "Claim form",
    "doc_policy_copy": "Copy of your policy",
    "doc_id_proof": "Identity proof",
    "doc_discharge_summary": "Discharge summary",
    "doc_hospital_bills": "Hospital bills",
    "doc_payment_receipts": "Payment receipts",
    "doc_investigation_reports": "Investigation reports",
    "doc_prescriptions": "Prescriptions",
    "doc_doctor_certificate": "Doctor's certificate",
    "doc_bank_details": "Bank details",
    "doc_pre_auth_letter": "Pre-authorisation letter",
    "doc_fir_or_police_report": "Police report",
    "doc_other_named_document": "Another document named in your policy",
}
_GENERIC_LABEL = "Checklist item"
_GENERAL_LABEL = "Often needed: {label}"

_NOT_FOUND: dict[ItemCategory, str] = {
    ItemCategory.deadline: (
        "I could not find this in the documents you uploaded. Ask your insurer what applies."
    ),
    ItemCategory.document: (
        "I could not find a list of documents in the documents you uploaded. "
        "Ask your insurer which documents they need."
    ),
    ItemCategory.step: (
        "I could not find this in the documents you uploaded. Ask your insurer how it works."
    ),
    ItemCategory.escalation: (
        "I could not find the grievance route in the documents you uploaded. "
        "Look for the grievance section of your policy document, or ask your insurer."
    ),
    ItemCategory.general: "I could not find general information on this.",
}
_POLICY_DETAIL = (
    "Your policy text, quoted below, says this. It is shown as written. "
    "Your insurer decides how it applies."
)
_CONFLICT_DETAIL = (
    "Your documents appear to say different things here. Both passages are quoted below. "
    "Check with your insurer."
)
_GENERAL_DETAIL = (
    "General information about claims, not from your policy. "
    "It is often asked for. It is not a requirement set by your insurer."
)
_DUE_DATE = (
    "Counted from the {anchor} date you gave, the period in the clause quoted above would end on "
    "{date}. Your insurer decides how the period is counted. Confirm with them."
)
_DUE_HOURS = "This clause is stated in hours. I do not turn that into a date."
_DUE_NEEDS_DATE = "Add your {anchor} date to see when this period would end."
_DUE_UNPARSED = (
    "I could not turn this clause into a date. Read the quote and confirm with your insurer."
)
# Scanned documents (Slice 6): the quote is our machine reading, not the document itself.
SCAN_NOTICE = (
    "Part of this was read from your scan. Reading a scan can go wrong. "
    "Check the quoted text against your original document."
)
UNREADABLE_PAGES_NOTICE = (
    "Some pages of your scan could not be read, so something may be missing here."
)
SCAN_DETAIL = (
    "Our reading of your scan, quoted below, says this. It may contain reading mistakes. "
    "Check it against your original document. Your insurer decides how it applies."
)
SCAN_CONFLICT_DETAIL = (
    "Your documents appear to say different things here. Both passages are quoted below, and at "
    "least one was read from your scan. Check your original document, and check with your insurer."
)
DUE_SCAN = (
    "This clause was read from your scan, so I do not turn it into a date. "
    "Check it against your original document and confirm with your insurer."
)
# Regulatory text (Slice 9): what a document says, never what happens to the user's claim.
REGULATION_DETAIL = (
    "This is regulatory text, not your policy. The passage quoted below is shown as written. "
    "Your insurer decides your claim."
)
VERSION_PUBLISHER = "Publisher: {publisher}."
VERSION_REFERENCE = "Reference: {reference}."
VERSION_IN_FORCE_FROM = "In force from {date}."
VERSION_CHANGED = "This is the version in force on {date}. It has changed since."
REGULATION_SCAN_NOTE = "This passage was read from a scanned page and checked by reviewers."
SOURCE_WITHDRAWN = "This source has been withdrawn."
NEED_EVENT_DATE = "I need the date of the event to know which rules applied."
NO_VERSION_FOR_DATE = "I cannot determine from the library which rules applied on that date."
UNCLEAR_QUESTION_DATE = (
    "I cannot tell which date you mean. Please give one date that exists, with day, month and year."
)

QUOTE_SEPARATOR = "\n\n"  # joins the quotes of a conflict item (D13)

ALL_TEMPLATES: tuple[str, ...] = (
    DISCLAIMER, CHECKLIST_NOTE, TICK_NOTE, *CATEGORY_HEADINGS.values(), *_LABELS.values(),
    _GENERIC_LABEL, _GENERAL_LABEL, *_NOT_FOUND.values(), _POLICY_DETAIL, _CONFLICT_DETAIL,
    _GENERAL_DETAIL, _DUE_DATE, _DUE_HOURS, _DUE_NEEDS_DATE, _DUE_UNPARSED, SCAN_NOTICE,
    UNREADABLE_PAGES_NOTICE, SCAN_DETAIL, SCAN_CONFLICT_DETAIL, DUE_SCAN,
    REGULATION_DETAIL, VERSION_PUBLISHER, VERSION_REFERENCE, VERSION_IN_FORCE_FROM,
    VERSION_CHANGED, REGULATION_SCAN_NOTE, SOURCE_WITHDRAWN, NEED_EVENT_DATE,
    NO_VERSION_FOR_DATE, UNCLEAR_QUESTION_DATE,
)  # fmt: skip


class RenderedItem(BaseModel):
    """What the user sees. ``verbatim_fields`` names the fields that are quotes, not templates."""

    model_config = ConfigDict(frozen=True)

    item_code: str
    category: ItemCategory
    label: str
    detail: str
    due_note: str | None = None
    quote: str | None = None
    version_note: str | None = None  # regulation only: publisher, reference, dates, status
    verbatim_fields: tuple[str, ...] = ("quote",)

    def template_strings(self) -> list[str]:
        """Every non-quote string, for banned-phrase checks."""
        out = [self.label, self.detail]
        if self.due_note:
            out.append(self.due_note)
        if self.version_note:
            out.append(self.version_note)
        return out


def format_date(d: date) -> str:
    return f"{d.day} {calendar.month_name[d.month]} {d.year}"


def label_for(label_code: str) -> str:
    return _LABELS.get(label_code, _GENERIC_LABEL)


def _from_scan(item: ChecklistItem) -> bool:
    return item.citation is not None and item.citation.read_by is TextSource.ocr


def _due_note(item: ChecklistItem) -> str | None:
    if item.category is not ItemCategory.deadline or not item.found or item.conflict:
        return None
    if _from_scan(item):
        return DUE_SCAN
    rule = item.rule
    if rule is None:
        return _DUE_UNPARSED
    anchor = str(rule.get("anchor", "event"))
    if item.due_date is not None:
        return _DUE_DATE.format(anchor=anchor, date=format_date(item.due_date))
    if rule.get("unit") == "hours":
        return _DUE_HOURS
    return _DUE_NEEDS_DATE.format(anchor=anchor)


def version_change_note(
    as_of: date, effective_from: date | None, effective_to: date | None, today: date
) -> str | None:
    """The label for a dated version that is no longer today's; ``None`` if there is nothing to say.

    ``effective_to`` is exclusive.
    """
    if effective_from is None or effective_to is None:
        return None
    if not (effective_from <= as_of < effective_to <= today):
        return None
    return VERSION_CHANGED.format(date=format_date(as_of))


def _version_note(
    item: ChecklistItem, as_of: date | None, today: date | None, withdrawn: bool
) -> str:
    cite = item.citation
    assert cite is not None  # a found item with basis regulation_says always has one
    parts: list[str] = []
    if cite.publisher:
        parts.append(VERSION_PUBLISHER.format(publisher=cite.publisher))
    if cite.reference_no:
        parts.append(VERSION_REFERENCE.format(reference=cite.reference_no))
    if cite.effective_from is not None:
        parts.append(VERSION_IN_FORCE_FROM.format(date=format_date(cite.effective_from)))
    if as_of and today:
        changed = version_change_note(as_of, cite.effective_from, cite.effective_to, today)
        if changed:
            parts.append(changed)
    if _from_scan(item):
        parts.append(REGULATION_SCAN_NOTE)
    if withdrawn:
        parts.append(SOURCE_WITHDRAWN)
    return " ".join(parts)


def render(
    item: ChecklistItem,
    *,
    as_of: date | None = None,
    today: date | None = None,
    withdrawn: bool = False,
) -> RenderedItem:
    """Label, detail and quote for one item, from templates; the quote is verbatim source text.

    ``as_of``, ``today`` and ``withdrawn`` only affect regulation items: without the two dates no
    "has changed since" label can be made.
    """
    if not item.found:
        return RenderedItem(
            item_code=item.item_code,
            category=item.category,
            label=label_for(item.label_code),
            detail=_NOT_FOUND[item.category],
        )
    quote = item.citation.quote if item.citation else None
    if item.basis is Basis.general_information:
        return RenderedItem(
            item_code=item.item_code,
            category=item.category,
            label=_GENERAL_LABEL.format(label=label_for(item.label_code)),
            detail=_GENERAL_DETAIL,
            quote=quote,
        )
    if item.basis is Basis.regulation_says:
        return RenderedItem(
            item_code=item.item_code,
            category=item.category,
            label=label_for(item.label_code),
            detail=REGULATION_DETAIL,
            quote=quote,
            version_note=_version_note(item, as_of, today, withdrawn),
        )
    if _from_scan(item):
        detail = SCAN_CONFLICT_DETAIL if item.conflict else SCAN_DETAIL
    else:
        detail = _CONFLICT_DETAIL if item.conflict else _POLICY_DETAIL
    return RenderedItem(
        item_code=item.item_code,
        category=item.category,
        label=label_for(item.label_code),
        detail=detail,
        due_note=_due_note(item),
        quote=quote,
    )
