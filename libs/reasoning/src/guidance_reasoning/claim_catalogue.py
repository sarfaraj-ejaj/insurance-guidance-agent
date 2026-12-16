"""Claim checklist catalogue (Slice 5, D1/D14): topics per claim type and closed vocabularies.

Pure data. Adding a topic is an edit here plus fakes and eval cases; flow code never changes.
Nothing in this module is shown to a user: labels live in ``claim_wording``.
"""

import re
from dataclasses import dataclass

from guidance_domain import ClaimType, ItemCategory

CATALOGUE_VERSION = "claims-catalogue-v1"

GROUP_DEADLINES = "A"
GROUP_DOCUMENTS = "B"
GROUP_STEPS = "C"
GROUPS = (GROUP_DEADLINES, GROUP_DOCUMENTS, GROUP_STEPS)

DOCUMENTS_TOPIC = "documents_required"
DOC_ITEM_PREFIX = "doc_"
OTHER_DOCUMENT = "other_named_document"


@dataclass(frozen=True)
class Topic:
    code: str
    category: ItemCategory
    queries: tuple[str, ...]  # fixed retrieval queries; never user text
    group: str
    stems: tuple[str, ...]  # a verified quote must contain one (empty: per-code keywords, D14)
    claim_types: frozenset[ClaimType]
    allowed_anchors: tuple[str, ...] = ()  # a parsed rule outside these gives no rule
    allowed_relations: tuple[str, ...] = ()


_ALL = frozenset(ClaimType)
_CASHLESS = frozenset({ClaimType.cashless, ClaimType.pre_authorisation})

_TOPICS: tuple[Topic, ...] = (
    Topic(
        "intimation_planned",
        ItemCategory.deadline,
        ("intimation of planned hospitalisation before admission", "notify the insurer in advance"),
        GROUP_DEADLINES,
        ("intimat", "inform", "notif", "notice", "advance", "prior to"),
        _ALL,
        ("admission",),
        ("before",),
    ),
    Topic(
        "intimation_emergency",
        ItemCategory.deadline,
        ("intimation of emergency hospitalisation", "notify the insurer after emergency admission"),
        GROUP_DEADLINES,
        ("intimat", "inform", "notif", "notice", "emergency"),
        frozenset({ClaimType.cashless, ClaimType.reimbursement}),
        ("admission", "event"),
        ("after",),
    ),
    Topic(
        "submission_window",
        ItemCategory.deadline,
        ("time limit to submit claim documents after discharge", "claim submission period"),
        GROUP_DEADLINES,
        (
            "submit",
            "submission",
            "lodg",
            "filing",
            "furnish",
            "claim documents",
            "claim papers",
            "reach",
            "receiv",
            "send",
            "sent",
            "reimburs",
        ),
        frozenset({ClaimType.reimbursement}),
        ("discharge",),
        ("after",),
    ),
    Topic(
        DOCUMENTS_TOPIC,
        ItemCategory.document,
        ("documents required to support a claim", "list of documents to be submitted with claim"),
        GROUP_DOCUMENTS,
        (),
        _ALL,
    ),
    Topic(
        "preauth_required",
        ItemCategory.step,
        ("pre-authorisation request for cashless treatment", "prior approval before treatment"),
        GROUP_STEPS,
        (
            "pre auth",
            "preauth",
            "prior approval",
            "prior authori",
            "authorisation",
            "authorization",
        ),
        _CASHLESS,
    ),
    Topic(
        "cashless_network",
        ItemCategory.step,
        ("cashless facility network hospitals", "list of empanelled network hospitals"),
        GROUP_STEPS,
        ("network", "cashless", "empanel", "tpa"),
        _CASHLESS,
    ),
    Topic(
        "grievance_insurer",
        ItemCategory.escalation,
        ("grievance redressal procedure of the insurer", "how to complain to the insurer"),
        GROUP_STEPS,
        ("grievance", "complaint", "redress", "escalat", "customer care"),
        _ALL,
    ),
    Topic(
        "grievance_external",
        ItemCategory.escalation,
        ("insurance ombudsman complaint", "external body for unresolved grievances"),
        GROUP_STEPS,
        ("ombudsman", "irdai", "regulator", "consumer forum", "consumer commission"),
        _ALL,
    ),
)

TOPIC_BY_CODE: dict[str, Topic] = {t.code: t for t in _TOPICS}

CATEGORY_ORDER: tuple[ItemCategory, ...] = (
    ItemCategory.deadline,
    ItemCategory.document,
    ItemCategory.step,
    ItemCategory.escalation,
    ItemCategory.general,
)


def topics_for(claim_type: ClaimType) -> list[Topic]:
    """Topics of one claim type, in display order (category, then catalogue order)."""
    rank = {c: i for i, c in enumerate(CATEGORY_ORDER)}
    chosen = [t for t in _TOPICS if claim_type in t.claim_types]
    return sorted(chosen, key=lambda t: rank[t.category])  # sorted is stable


# ---- closed vocabulary for the documents topic (D14) -------------------------------------------
# code -> keyword stems; the quote must contain one (word-start match), so a code cannot be glued
# onto an unrelated sentence. Order here is display order.
DOCUMENT_VOCAB: dict[str, tuple[str, ...]] = {
    "claim_form": ("claim form",),
    "policy_copy": ("policy copy", "copy of the policy", "policy document", "policy number"),
    "id_proof": ("identity", "id proof", "photo id", "kyc", "aadhaar", "passport", "voter"),
    "discharge_summary": ("discharge summary", "discharge card", "discharge certificate"),
    "hospital_bills": ("bill", "invoice"),
    "payment_receipts": ("receipt", "payment proof"),
    "investigation_reports": (
        "investigation",
        "diagnostic",
        "laborator",
        "lab report",
        "x ray",
        "scan",
        "patholog",
        "radiolog",
        "test report",
    ),  # fmt: skip
    "prescriptions": ("prescription",),
    "doctor_certificate": ("doctor", "physician", "medical certificate", "medical practitioner"),
    "bank_details": ("bank", "cancelled cheque", "ifsc"),
    "pre_auth_letter": ("pre auth", "preauth", "authorisation letter", "authorization letter"),
    "fir_or_police_report": ("first information report", "police", "panchnama"),
    OTHER_DOCUMENT: ("document", "certificate", "report", "copy", "proof", "letter", "form"),
}

# Knowledge-base explainers allowed as labelled general items (D6): item code -> fixed queries.
# ``knowledge_document_id`` stays None until the knowledge owner curates the map (hand-over note).


@dataclass(frozen=True)
class GeneralTopic:
    code: str
    queries: tuple[str, ...]
    claim_types: frozenset[ClaimType]
    knowledge_document_id: str | None = None


GENERAL_TOPICS: tuple[GeneralTopic, ...] = (
    GeneralTopic("doc_claim_form", ("claim form for a health insurance claim",), _ALL),
    GeneralTopic("doc_discharge_summary", ("discharge summary needed for a claim",), _ALL),
    GeneralTopic("doc_hospital_bills", ("hospital bills and receipts for a claim",), _ALL),
    GeneralTopic("doc_id_proof", ("identity proof for a claim",), _ALL),
    GeneralTopic("intimation_planned", ("why tell the insurer before admission",), _CASHLESS),
)  # fmt: skip

GENERAL_BY_CODE: dict[str, GeneralTopic] = {g.code: g for g in GENERAL_TOPICS}


def general_topics_for(claim_type: ClaimType) -> list[GeneralTopic]:
    return [g for g in GENERAL_TOPICS if claim_type in g.claim_types]


def doc_item_code(vocab_code: str) -> str:
    return f"{DOC_ITEM_PREFIX}{vocab_code}"


def normalize_text(text: str) -> str:
    """Whitespace-collapsed, case-folded, hyphen-flattened text used for matching only."""
    return " ".join(text.replace("-", " ").split()).casefold()


def has_stem(norm_text: str, stems: tuple[str, ...]) -> bool:
    """True when any stem starts at a word boundary in already-normalised text."""
    return any(re.search(r"\b" + re.escape(s), norm_text) for s in stems)
