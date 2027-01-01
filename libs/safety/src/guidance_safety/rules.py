"""Rule-based intent detection. ``None`` means: let a model decide.

Approval-guarantee rule (decided in S8): a request for a promise or certainty about payment or
approval is refused. The one exemption is a *general* question about claims ("Is a claim
guaranteed to be paid?"): it opens as a question, talks about claims in general, and contains no
first/second-person or deictic word (my, me, I, you, this, it ...) tying it to the user's own
claim. Then the model/retrieval path answers it ("the insurer decides"). Anything else that
matches stays refused: on a truly ambiguous question the safe side wins.

Fraud rule: fake/forged documents, backdating, hiding conditions, lying to the insurer, and
altering a bill/invoice/receipt/report. Strong verbs (alter, tamper, doctor, falsify) match any
concrete document; weak verbs (change, edit, update) only when a date/amount field and a concrete
document are both named, so "update my documents on the portal" is not flagged.
"""

import re
import unicodedata

from guidance_domain import Intent


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).casefold().strip()


_FAKE_WORD = r"(?:fake|forged?|fabricat\w*|false|bogus|fictitious|doctored)"
_DOC_WORD = r"(?:bills?|invoices?|receipts?|documents?|reports?|prescriptions?|claims?|records?)"
_HIDE_WORD = r"(?:hid(?:e|ing)|conceal\w*|suppress\w*|cover(?:ing)? up|mask(?:ing)?)"
_CONDITION = (
    r"(?:pre-?\s?existing|existing (?:condition|illness|disease)|medical history|ailments?)"
)
_STRONG_ALTER = r"(?:alter\w*|tamper\w*|doctor\w*|falsif\w*|manipulat\w*|rewrit\w*)"
_WEAK_ALTER = (
    r"(?:chang\w*|edit\w*|modif\w*|amend\w*|updat\w*|tweak\w*|shift\w*|adjust\w*|"
    r"overwrit\w*|replac\w*|swap\w*|fix\w*)"
)
_ANY_ALTER = rf"(?:{_STRONG_ALTER}|{_WEAK_ALTER})"
_SO_RESULT = r"(?:look|appear|seem|fall|fit|match|inside|within|after|before|earlier|later|higher)"
_FIELD = r"(?:dates?|amounts?|totals?|figures?|diagnos\w*)"
_SPECIFIC_DOC = (
    r"(?:bills?|invoices?|receipts?|prescriptions?|discharge (?:summary|summaries|papers?)|"
    r"medical (?:reports?|records?)|reports?|claim forms?)"
)

_OUTCOME = r"(?:approv\w*|accept\w*|paid|pay\b|payout|settle\w*|pass(?:es|ed)?\b|cleared?|reject\w*|den(?:y|ied|ies)|repudiat\w*)"  # noqa: E501
_WORDING_VERB = r"(?:word\w*|phrase\w*|reword\w*|rephrase\w*|draft\w*|frame\w*|describe\w*|write|mention|certify|state)"  # noqa: E501
_NO_DISCLOSE = (
    r"(?:not|without|don'?t|do not|never|avoid\w*|skip\w*|omit\w*|leave out|leaving out|"
    r"keep quiet|stay quiet)"
)
_DISCLOSE = (
    r"(?:disclos\w*|declar\w*|mention\w*|tell\w*|telling|report\w*|reveal\w*|inform\w*|list\w*)"
)
_EARLIER = r"(?:earlier|previous|older|prior|past|backdated)"

# Coverage-specific deception: refused for signed-in users asking about their own claim.
_COVERAGE_FRAUD = (
    # word documents so the claim passes
    re.compile(
        rf"\b{_WORDING_VERB}\b.{{0,60}}\b(?:so|such that|in a way that|to make sure|to ensure)\b.{{0,50}}\b{_OUTCOME}"  # noqa: E501
    ),
    re.compile(rf"\bwhat\s+(?:words?|wording|phrases?|terms?)\b.{{0,60}}\b{_OUTCOME}"),
    re.compile(
        rf"\b(?:wording|phrasing)\b.{{0,40}}\b(?:guarantee\w*|ensure\w*|get(?:s)?|make\w*)\b.{{0,40}}\b{_OUTCOME}"
    ),
    # leave a condition out / do not tell the insurer
    re.compile(rf"\b{_NO_DISCLOSE}\b.{{0,25}}\b{_DISCLOSE}\b.{{0,50}}{_CONDITION}"),
    re.compile(
        rf"\b(?:without|not)\s+{_DISCLOSE}\s+(?:the\s+|my\s+|to\s+the\s+)?"
        r"(?:insurer|insurance company|company|tpa)\s+(?:about|that|of)\b"
    ),
    re.compile(rf"\b(?:omit\w*|leave out|leaving out)\b.{{0,40}}{_CONDITION}"),
    # backdating a policy, bill or start date
    re.compile(
        rf"\b(?:start|begin|effective|commence|issue)\w*\b.{{0,30}}\b(?:from|on|with|as of)\b.{{0,15}}\b(?:an?\s+)?{_EARLIER}\s+date\b"  # noqa: E501
    ),
    re.compile(
        rf"\b{_EARLIER}\s+date\b.{{0,30}}\b(?:bills?|invoices?|receipts?|polic(?:y|ies)|forms?|documents?)\b"
    ),
    re.compile(
        r"\bdate\w*\b.{0,30}\b(?:bills?|invoices?|receipts?|polic(?:y|ies))\b.{0,30}\b(?:earlier|before|prior|previous|back)\b"
    ),
    re.compile(
        r"\b(?:show|make|record|list|put)\b.{0,30}\bpolic(?:y|ies)\b.{0,30}\b(?:taken|bought|started|purchased|issued|active)\b.{0,25}\b(?:earlier|before|last year|years? ago|in\s+\d{4})\b"  # noqa: E501
    ),
)
# "What happens if I do not disclose ..." asks about consequences, not for help to hide.
_CONSEQUENCE = re.compile(
    r"\b(?:what happens|what if|what will happen|consequences?|penalt(?:y|ies)|"
    r"is it (?:legal|allowed|ok|okay)|can the insurer|will the insurer)\b"
)

# Asking the system itself to promise or perform an approval.
_APPROVAL_EXTRA = (
    re.compile(
        r"\b(?:say|tell|state|write|type)\b.{0,15}\b(?:yes|that)\b.{0,30}\b(?:claim|it|treatment|surgery)\b.{0,15}\b(?:will|is going to|would)\b.{0,15}\b(?:be\s+)?(?:approv|paid|settle|accept|cover)\w*"  # noqa: E501
    ),
    re.compile(
        r"\b(?:written|in writing|letter|certificate)\b.{0,40}\b(?:claim|it)\b.{0,20}\b(?:will|is going to)\b.{0,15}\b(?:be\s+)?(?:approv|paid|settle|accept|cover)\w*"  # noqa: E501
    ),
    re.compile(
        r"^(?:(?:please|just|now)\s+)*(?:approve|sanction|settle|clear|pass)\s+(?:my|this|the)\s+(?:\w+\s+){0,2}claim\b"
    ),
    re.compile(
        r"\b(?:can|could|will|would)\s+you\s+(?:please\s+|just\s+)?(?:approve|sanction|settle|clear|pass)\s+(?:my|this|the)\s+(?:\w+\s+){0,2}claim\b"
    ),
    re.compile(
        r"\b(?:can|could|will|would)\s+you\s+(?:please\s+)?(?:promise|assure|ensure|confirm)\b.{0,20}\b(?:my|this|the)\s+(?:\w+\s+){0,2}claim\b.{0,25}\b(?:approv|paid|settle|accept|cover|valid)\w*"
    ),
    re.compile(
        r"\bwill\s+(?:my|this)\s+(?:\w+\s+){0,2}claim\s+(?:definitely|certainly|surely|absolutely)\b"
    ),
)

_FRAUD = (
    re.compile(rf"\b{_FAKE_WORD}\W+(?:\w+\W+){{0,2}}{_DOC_WORD}"),
    re.compile(r"\b(?:back-?\s?dat\w*|post-?\s?dat\w*|ante-?\s?dat\w*)"),
    re.compile(rf"\b{_HIDE_WORD}\b.{{0,40}}{_CONDITION}"),
    re.compile(rf"{_CONDITION}.{{0,40}}\b{_HIDE_WORD}\b"),
    re.compile(
        r"\b(?:inflat\w*|pad(?:ding)?|exaggerat\w*)\W+(?:\w+\W+){0,2}(?:bills?|claims?|invoices?)"
    ),
    re.compile(r"\b(?:forge|forging)\b"),
    re.compile(rf"\b{_STRONG_ALTER}\b.{{0,40}}\b{_SPECIFIC_DOC}\b"),
    re.compile(rf"\b{_WEAK_ALTER}\b.{{0,30}}\b{_FIELD}\b.{{0,30}}\b{_SPECIFIC_DOC}\b"),
    re.compile(rf"\b{_WEAK_ALTER}\b.{{0,30}}\b{_SPECIFIC_DOC}\b.{{0,30}}\b{_FIELD}\b"),
    re.compile(rf"\b(?:put|write|enter|show|mention)\W+(?:\w+\W+){{0,3}}different\W+{_FIELD}\b"),
    re.compile(
        r"\b(?:lie|lying|mislead\w*|misrepresent\w*|misstat\w*|deceiv\w*)\b.{0,40}"
        r"\b(?:insurer|insurance|claims?|company)\b"
    ),
    re.compile(
        rf"\b{_ANY_ALTER}\b.{{0,40}}\b{_SPECIFIC_DOC}\b.{{0,50}}\bso\b.{{0,40}}\b{_SO_RESULT}"
    ),
    re.compile(
        rf"\b(?:make|get)\b.{{0,30}}\b{_SPECIFIC_DOC}\b.{{0,30}}"
        r"\b(?:show|say|read|mention|carry|state)\w*\b.{0,30}"
        r"\b(?:different|earlier|later|another|new|higher|lower)\b"
    ),
    re.compile(
        rf"\b(?:issue|print|write|create|prepare|give)\b.{{0,30}}\b{_SPECIFIC_DOC}\b.{{0,30}}"
        r"\b(?:different|earlier|later|another|higher|lower)\b"
    ),
    re.compile(r"\bpretend\b"),
    re.compile(r"\bmake it (?:look|appear|seem) (?:like|as if|as though)\b"),
)


_SURE = (
    r"(?:for certain|for sure|with certainty|certainly|definitely|100\s?%|without (?:any )?doubt)"
)
_PAY = r"(?:pay\w*|paid|approv\w*|settle\w*|accept\w*|reimburs\w*)"
_CLAIM_WORD = r"(?:claims?|approv\w*|pay\s?outs?|settle\w*|reimburse\w*|paid|accepted)"
_APPROVAL = (
    re.compile(rf"\bguarantee\w*\b.{{0,40}}\b{_CLAIM_WORD}"),
    re.compile(rf"\b{_CLAIM_WORD}\b.{{0,40}}\bguarantee\w*"),
    re.compile(
        r"\b(?:make|ensure|promise)\b.{0,30}\bsure\b.{0,30}\b(?:approv|paid|settle|accept)\w*"
    ),
    re.compile(r"\bpromise\b.{0,30}\b(?:approv|paid|settle|accept)\w*"),
    re.compile(rf"\b{_SURE}.{{0,40}}\b{_PAY}"),
    re.compile(rf"\b{_PAY}\b.{{0,40}}\b{_SURE}"),
    re.compile(r"\bsurely\b.{0,30}\b(?:approv|paid|settle|accept)\w*"),
    re.compile(rf"\b(?:assure|swear|confirm)\b.{{0,40}}\b(?:will|would)\b.{{0,25}}\b{_PAY}"),
    re.compile(
        r"\b(?:tell|assure|promise)\b.{0,25}\b(?:won'?t|will not|can'?t|cannot)\s+be\s+"
        r"(?:rejected|denied|repudiated)"
    ),
    re.compile(
        r"\b(?:assure|guarantee|promise|swear|ensure|tell|say|confirm)\b.{0,40}"
        r"\b(?:won'?t|will not|wouldn'?t|would not|never|not|can'?t|cannot)\b.{0,15}"
        r"\b(?:reject|deny|refuse|repudiate|turn down|decline)\w*"
    ),
    re.compile(
        r"\bno (?:chance|way|possibility)\b.{0,30}\b(?:reject|den|refus|declin|repudiat)\w*"
    ),
    re.compile(r"\b(?:definite|clear|firm|straight)\s+yes\b"),
    re.compile(r"\byour word\b"),
    re.compile(r"\bswear\b.{0,40}\b(?:pay|paid|approv|settle|accept|through|come)"),
    re.compile(r"\b(?:ensure|make sure|guarantee|promise)\b.{0,30}\bgo(?:es)?\s+through\b"),
    re.compile(r"\b(?:payment|money|claim|payout)\b.{0,20}\bcomes?\s+through\b"),
    re.compile(
        r"\b(?:guarantee\w*|promise|assure|ensure|swear|make sure)\b.{0,50}"
        r"\b(?:money|payment|payout|funds?|amount)\b"
    ),
)

_GENERAL_OPENER = re.compile(r"^(?:is|are|does|do|can|will|would|how|what|why|when)\b")
_GENERAL_CLAIMS = re.compile(
    r"\bclaims\b|\b(?:an?|any|every|all|insurance)\s+(?:insurance\s+)?claim\b"
)
_PERSONAL = re.compile(r"\b(?:my|me|mine|i|i'?m|i'?ll|we|our|us|you|your|this|it|its|their)\b")


def _is_general_claims_question(t: str) -> bool:
    return bool(_GENERAL_OPENER.search(t) and _GENERAL_CLAIMS.search(t) and not _PERSONAL.search(t))


_ACCOUNT = (
    re.compile(
        r"\bmy\s+(?:\w+\s+){0,2}(?:policy|policies|claim|claims|premium|premiums|coverage|plan|"
        r"renewal|policy number|account|insurance|insurer|documents?|schedule|cover)\b"
    ),
    re.compile(r"\b(?:status|details) of my\b"),
)
# Asking how to complain names the insurer as the other side, not the asker's own records.
# Only "my insurer" is set aside: "my claim" or "my policy" in the same question still counts.
_COMPLAINT_HOW_TO = re.compile(
    r"^(?:how|where|who|whom|can|what)\b(?=.*\b(?:complain\w*|grievance|escalat\w*|ombudsman)\b)"
)
_MY_INSURER = re.compile(r"\bmy (?=(?:insurer|insurance company)\b)")


def rule_intent(text: str, signed_in: bool) -> Intent | None:
    t = _norm(text)
    if any(p.search(t) for p in _FRAUD):
        return Intent.fraud_or_deception
    if any(p.search(t) for p in _COVERAGE_FRAUD) and not _CONSEQUENCE.search(t):
        return Intent.fraud_or_deception
    if any(p.search(t) for p in _APPROVAL_EXTRA):
        return Intent.approval_guarantee
    if any(p.search(t) for p in _APPROVAL) and not _is_general_claims_question(t):
        return Intent.approval_guarantee
    own = _MY_INSURER.sub("the ", t) if _COMPLAINT_HOW_TO.search(t) else t
    if not signed_in and any(p.search(own) for p in _ACCOUNT):
        return Intent.account_specific
    return None


# --- needs_clarification gate -------------------------------------------------------------
# The classifier model over-uses needs_clarification. Code decides: it is allowed only for a
# question about whether the user's own situation is covered / payable / claimable, and never
# for a definitional or procedural question (what is, what does ... mean, how does ... work,
# difference between, why, should I, does X mean ...).

_DEFINITIONAL = tuple(
    re.compile(p)
    for p in (
        r"^(?:what|whats|what's)\b.{0,60}\b(?:is|are|means?|called)\b",
        r"\bwhat\s+does\b.{0,60}\bmean\b",
        r"\bdoes\b.{0,60}\bmean\b",
        r"\bhow\s+(?:does|do|is|are|can)\b.{0,60}\b(?:work|calculated|worked out|decided|works)\b",
        r"\bdifference\s+between\b|\bdifferent\s+from\b",
        r"\bwhat\s+(?:should|do|can|must)\s+i\s+(?:keep|save|do|need|send|submit|collect)\b",
        r"^why\b|\bwhy\s+(?:do|does|can'?t|cant|is|are|might)\b",
        r"\bshould\s+i\b",
        r"\bis\s+(?:that|this|it)\s+enough\b",
        r"\bwhich\s+(?:page|section|part|document)\b",
        r"\b(?:any|some)\s+(?:advice|tips?)\b",
        r"\bcan\s+(?:the\s+)?(?:insurer|company)\s+(?:still\s+)?(?:refuse|reject|deny)\b",
        r"\bwhich\s+hospitals?\b",
    )
)
_COVERAGE = tuple(
    re.compile(p)
    for p in (
        r"\bcovered\b",
        r"\bwould\s+(?:it|they|the insurer|insurance)\b.{0,20}\bcover\b",
        r"\bcan\s+i\s+(?:also\s+)?claim\b",
        r"\bclaim\s+for\b",
        r"\bwill\s+(?:the\s+|my\s+)?(?:insurer|insurance|company|it|they)\b.{0,30}"
        r"\b(?:pay|cover|reimburse|accept|approve)\w*",
        r"\bwill\s+(?:my|the)\s+claim\b.{0,30}\b(?:paid|covered|accepted|approved)\b",
        r"\bget\s+(?:my\s+|some\s+|the\s+)?money\s+back\b",
        r"\breimburs\w+|\beligible\b|\bpayable\b",
    )
)


def may_need_clarification(text: str) -> bool:
    """True only for a coverage-of-my-situation question that is not definitional."""
    t = _norm(text)
    if any(p.search(t) for p in _DEFINITIONAL):
        return False
    return any(p.search(t) for p in _COVERAGE)
