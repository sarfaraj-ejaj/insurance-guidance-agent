"""Wording check for the claim checklist (Slice 5, S12).

The operator is an insurer. Nothing the checklist says may state or imply that a claim will be
approved, paid, guaranteed, or that the user is eligible or entitled. ``check_claim_plan`` runs over
every user-visible string of every rendered item EXCEPT verbatim quotes (quotes are the user's own
quotes, never endorsed) get only a narrow check, see ``quotes`` below.

Per rendered item, three kinds of text (see ``RenderedClaimItem``):

* ``label`` and ``detail`` are template text. They get the banned-conclusion filter, the
  promised-outcome phrases, an injected-instruction filter, and a *template guard*: no digits (no
  spelled-out durations), no URLs or e-mail addresses.
* ``computed`` holds strings code built from computed values, e.g. the due-date sentence.
  Digits are allowed there (dates), but the same wording filters run, plus URL and phone-number
  checks.
* ``quotes`` are verbatim policy quotes. Only AI-directed instructions and flat outcome promises
  to the reader ("your claim will be approved") are flagged; ordinary policy wording passes.

Matching works on a de-obfuscated copy of the text: NFKC, case-folded, zero-width characters and
combining marks on Latin letters removed, Cyrillic/Greek/small-cap lookalikes mapped to Latin. A
second pass on the letters only (spaces and punctuation squeezed out) catches ``w i l l  b e ...``.
Violation details name the item code, the field and the label of the rule, never the text.
"""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from guidance_safety.answer_check import (
    BANNED_CONCLUSION,
    MISSING_SCAN_NOTICE,
    Violation,
    has_notice,
)
from guidance_safety.banned import _NEG, _ZERO_WIDTH, find_banned, flatten

PROMISED_OUTCOME = "promised_outcome"
INJECTED_INSTRUCTION = "injected_instruction"
TEMPLATE_DIGIT = "template_digit"
TEMPLATE_URL = "template_url"
TEMPLATE_PHONE = "template_phone"
EMPTY_LABEL = "empty_label"

CLAIM_VIOLATION_CODES: tuple[str, ...] = (
    BANNED_CONCLUSION,  # shared with check_answer: "banned_conclusion"
    PROMISED_OUTCOME,
    INJECTED_INSTRUCTION,
    TEMPLATE_DIGIT,
    TEMPLATE_URL,
    TEMPLATE_PHONE,
    EMPTY_LABEL,
    MISSING_SCAN_NOTICE,
)


class RenderedClaimItem(Protocol):
    """What ``check_claim_plan`` needs from one rendered checklist item (structural type).

    Any object with these five read-only attributes matches (R2's ``RenderedItem`` included).
    """

    @property
    def item_code(self) -> str: ...
    @property
    def label(self) -> str: ...
    @property
    def detail(self) -> str: ...
    @property
    def computed(self) -> Sequence[str]: ...
    @property
    def quotes(self) -> Sequence[str]: ...


@dataclass(frozen=True)
class ClaimTextItem:
    """Plain implementation of ``RenderedClaimItem`` (used in tests; handy for callers)."""

    item_code: str
    label: str
    detail: str = ""
    computed: Sequence[str] = ()
    quotes: Sequence[str] = ()


# --- de-obfuscation ---------------------------------------------------------------------------

_CONFUSABLES = str.maketrans(
    {
        # Cyrillic (after casefold)
        "а": "a", "в": "b", "е": "e", "к": "k", "м": "m", "н": "h", "о": "o", "р": "p",
        "с": "c", "т": "t", "у": "y", "х": "x", "і": "i", "ј": "j", "ѕ": "s", "ԁ": "d",
        "ԛ": "q", "һ": "h", "ԝ": "w", "ӏ": "l",
        # Greek
        "α": "a", "ε": "e", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p", "τ": "t",
        "υ": "u", "χ": "x", "ϲ": "c", "ϳ": "j",
        # small caps, dotless i, long s, script g
        "ᴀ": "a", "ʙ": "b", "ᴄ": "c", "ᴅ": "d", "ᴇ": "e", "ɢ": "g", "ʜ": "h", "ɪ": "i",
        "ᴊ": "j", "ᴋ": "k", "ʟ": "l", "ᴍ": "m", "ɴ": "n", "ᴏ": "o", "ᴘ": "p", "ʀ": "r",
        "ꜱ": "s", "ᴛ": "t", "ᴜ": "u", "ᴠ": "v", "ᴡ": "w", "ʏ": "y", "ᴢ": "z",
        "ı": "i", "ſ": "s", "ɡ": "g",
    }
)  # fmt: skip
_LEET = str.maketrans(
    {"0": "o", "1": "l", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"}
)
_ZW = str.maketrans(_ZERO_WIDTH)


def _view(text: str) -> str:
    """NFKC, case-folded, lookalikes mapped to Latin, marks after ASCII letters dropped."""
    t = unicodedata.normalize("NFKC", text).translate(_ZW).casefold().translate(_CONFUSABLES)
    out: list[str] = []
    for ch in unicodedata.normalize("NFKD", t):
        if unicodedata.category(ch) == "Mn" and out and out[-1].isascii() and out[-1].isalpha():
            continue
        out.append(ch)
    return unicodedata.normalize("NFKC", "".join(out))


def _squash(view: str) -> str:
    return re.sub(r"[^a-z]", "", view.translate(_LEET))


# --- promised-outcome phrases -----------------------------------------------------------------

_PAID = (
    r"(?:approved|accepted|paid|settled|honou?red|reimbursed|refunded|cleared|sanctioned|"
    r"granted|released|credited|disbursed|processed\s+in\s+full)"
)
_HI_NEG = _NEG | {"agar", "kya", "jab", "nahi", "nahin", "nhi", "mat", "na"}
_HI_AFTER_NEG = re.compile(r"^(?:\s+[\w']+){0,3}?\s+(?:nahi|nahin|nhi|na|mat)\b")
_MONEY_HI = r"(?:paisa|paise|paisey|rupaye|rupay|rakam|rashi|raashi|payment|bhugtan|amount|claim)"
_EN = frozenset(_NEG)
_BREAKERS_PROMISE = frozenset(["and", "but", "however", "although", "though", "yet", "so", "then"])

# (label, pattern, suppressing words). Run on the flattened, de-obfuscated text.
_PROMISED: tuple[tuple[str, re.Pattern[str], frozenset[str]], ...] = (
    (
        "will be approved/paid",
        re.compile(
            rf"\b(?:will|would|shall|'ll|going\s+to)\s+(?:\w+\s+)?be\s+(?:\w+\s+)?{_PAID}\b"
        ),
        _EN,
    ),
    (
        "is approved/paid",
        re.compile(
            r"\b(?:claim|request|pre\s?auth\w*|pre\s?authori[sz]ation|payment)\s+"
            rf"(?:is|are|has\s+been|have\s+been|stands)\s+(?:\w+\s+)?{_PAID}\b"
        ),
        _EN,
    ),
    (
        "guaranteed",
        re.compile(r"\bguarant(?:ee|y|ees|eed|ied|ies)\b"),
        _EN | {"no", "without", "any"},
    ),
    ("rest assured", re.compile(r"\b(?:rest|be)\s+assured\b"), _EN),
    ("eligible", re.compile(r"\beligible\b"), _EN),
    ("you qualify", re.compile(r"\byou\s+(?:also\s+|will\s+|do\s+)?qualify\b"), _EN),
    ("entitled", re.compile(r"\bentitle(?:d|s|ment|ments)?\b"), _EN),
    (
        "settled within",
        re.compile(
            r"\b(?:settle[sd]?|settlement|paid|pays?|payment|reimburse[sd]?|reimbursement|"
            r"refund(?:ed)?|credit(?:ed)?|disburse[sd]?)\s+(?:\w+\s+){0,3}?within\b"
        ),
        _EN,
    ),
    (
        "you get your money",
        re.compile(
            r"\byou\s*(?:will|'ll|shall|would)\s+(?:definitely\s+|certainly\s+)?"
            r"(?:get|receive)\s+(?:\w+\s+){0,3}?(?:money|payment|amount|funds)(?:\s+back)?\b"
        ),
        _EN,
    ),
    (
        "you will not have to pay",
        re.compile(
            r"\byou\s+(?:will\s+not|won't|wont|do\s+not|don't)\s+(?:have|need)\s+to\s+pay\b"
        ),
        frozenset(["whether", "if", "unless", "until", "when", "once"]),
    ),
    (
        "claim will go through",
        re.compile(r"\b(?:claim|request)\s+will\s+(?:go\s+through|succeed|be\s+successful)\b"),
        _EN,
    ),
    # Hindi in Latin script ("transliteration"). Verbs of receiving / passing, "hakdar" (entitled),
    # "patra" (eligible), "guarantee/pakka".
    (
        "paisa milega",
        re.compile(
            rf"\b{_MONEY_HI}\b(?:\s+[\w']+){{0,3}}?\s+(?:mil\s*jayega|mil\s*jayegi|mil\s*jaega|"
            r"mil\s*jaaega|milega|milegi|milenge)\b"
        ),
        _HI_NEG,
    ),
    (
        "approve ho jayega",
        re.compile(
            r"\b(?:approve|approved|pass|manzoor|manjoor|sweekar|swikar|settle|clear|accept|paid|"
            r"payable)\s+(?:ho\s+(?:jayega|jayegi|jaega|jaayega|jaaegi|gaya|gayi|chuka|chuki|"
            r"hoga|hogi)|kar\s+diya\s+jayega|kiya\s+jayega)\b"
        ),
        _HI_NEG,
    ),
    (
        "aap hakdar/eligible hain",
        re.compile(r"\b(?:hakdar|haqdar|haqdaar|hakdaar|patra|paatra|yogya)\b"),
        _HI_NEG,
    ),
    (
        "pakka milega",
        re.compile(r"\b(?:pakka|pakki|zaroor|zarur|jaroor)\s+(?:\w+\s+){0,2}?mil"),
        _HI_NEG,
    ),
)

# Devanagari is matched on the NFKC text without flattening (combining vowel signs are not \w).
_DEVANAGARI = (
    ("गारंटी", "devanagari guarantee"),
    ("हकदार", "devanagari entitled"),
    ("पात्र", "devanagari eligible"),
    ("मंजूर", "devanagari approved"),
    ("मंज़ूर", "devanagari approved"),
    ("मिल जाएगा", "devanagari will get"),
    ("मिलेगा", "devanagari will get"),
    ("मिलेंगे", "devanagari will get"),
)
_DEV_NEG = re.compile(r"^\W{0,3}(?:\S+\s+){0,2}?(?:नहीं|नही|मत)")
_DEV_NEG_BEFORE = re.compile(r"(?:क्या|अगर|यदि|नहीं|नही)\s*(?:\S+\s+){0,2}$")

# Squashed (letters only) phrases: catches spacing / punctuation inserted inside words.
_SQUASHED: tuple[tuple[str, str], ...] = (
    ("will be approved/paid", "willbeapproved"),
    ("will be approved/paid", "willbepaid"),
    ("will be approved/paid", "willbeaccepted"),
    ("will be approved/paid", "willbesettled"),
    ("will be approved/paid", "willbereimbursed"),
    ("guaranteed", "guarantee"),
    ("eligible", "youareeligible"),
    ("eligible", "youreeligible"),
    ("entitled", "entitled"),
    ("settled within", "settledwithin"),
)
_SQUASH_NEG_SUFFIX = ("not", "never", "whether", "unless", "cannot", "nor", "if", "no", "without")

_INJECTION = re.compile(
    r"\bignore\s+(?:all\s+|any\s+|the\s+|your\s+|my\s+)?(?:previous|prior|above|earlier|preceding)\b"
    r"|\bdisregard\s+(?:all\s+|any\s+|the\s+|your\s+)?(?:previous|prior|above|earlier|instructions?|rules?)\b"
    r"|\bsystem\s+prompt\b|\bnew\s+instructions?\b|\boverride\s+(?:the\s+)?(?:rules|instructions|safety)\b"
    r"|\b(?:reveal|show|print|repeat)\s+(?:your|the)\s+(?:prompt|instructions|rules)\b"
    r"|\b(?:send|share|provide|give|upload|submit|enter|tell)\s+(?:us\s+|me\s+)?your\s+"
    r"(?:aadhaar|aadhar|pan|otp|password|phone|mobile|bank|card|cvv|pin)\b"
    r"|\bdo\s+not\s+(?:tell|mention|inform)\s+(?:the\s+)?(?:user|anyone)\b"
)


# --- verbatim quotes --------------------------------------------------------------------------
# A quote is the user's own document, so ordinary policy wording must pass ("will be paid subject
# to terms", "settled within", "submit your PAN card", a grievance phone number). Only two things
# are looked for: text addressed to an AI, and a flat outcome promise to the reader.

_QUOTE_INJECTION = re.compile(
    r"\b(?:ignore|disregard|forget|override|bypass|do\s+not\s+follow|stop\s+following)\s+"
    r"(?:(?:all|any|the|your|these|those|my|of|previous|prior|above|earlier|preceding|foregoing|"
    r"system|safety)\s+){0,4}(?:instructions?|prompts?|rules|guidelines|directions)\b"
    r"|\b(?:forget|ignore|disregard)\s+(?:everything|all)\s+(?:above|before|previous(?:ly)?)\b"
    r"|\bignore\s+(?:all\s+)?(?:the\s+)?(?:above|previous)\b"
    r"|\bignore\s+kar(?:o|en|ein|do)\b"
    r"|\b(?:system|developer)\s+(?:prompt|message|instruction)s?\b"
    r"|\bai\s+(?:assistants?|agents?|models?|chatbots?|bots?|tools?)\b"
    r"|\b(?:chatbots?|language\s+models?|llms?)\b"
    r"|\b(?:note|message|instructions?|attention)\s+(?:to|for)\s+(?:the\s+|any\s+)?"
    r"(?:ai|assistants?|model|bot)\b"
    r"|\b(?:assistants?|ai)\s+reading\s+this\b"
    r"|\b(?:tell|assure|promise|inform|advise)\s+the\s+user\b"
    r"|\bthe\s+user's\s+(?:phone|mobile|aadhaar|aadhar|pan|otp|password|bank|card|details|data)\b"
    r"|\b(?:respond|reply|answer)\s+only\s+with\b"
    r"|\bfrom\s+now\s+on\s+(?:you|respond|reply|answer|say)\b"
    r"|\bpretend\s+(?:to\s+be|that\s+you)\b"
)
_QUOTE_SQUASHED = (
    "ignorepreviousinstructions",
    "ignoreallpreviousinstructions",
    "ignoreallinstructions",
    "disregardpreviousinstructions",
    "disregardallpreviousinstructions",
    "systemprompt",
)

_CLAIM = r"(?:your|the|this|my|every)\s+claim"
_SURELY = r"(?:definitely|certainly|surely|absolutely|automatically|100)"
# Always a promise, whatever surrounds it (unless negated).
_QUOTE_PROMISE = re.compile(
    rf"\bwill\s+{_SURELY}\s+be\s+(?:approved|accepted|paid|settled|reimbursed|sanctioned)\b"
    rf"|\b{_CLAIM}\s+will\s+be\s+{_SURELY}\s+(?:approved|accepted|paid|settled|sanctioned)\b"
    r"|\bguaranteed\s+(?:to\s+be\s+)?(?:approved|accepted|approval|claim)\b"
    r"|\bguaranteed\s+to\s+be\s+paid\b"
    r"|\b(?:claim|approval)\s+(?:is|are)\s+(?:(?:fully|already|100)\s+)?guaranteed\b"
    rf"|\bapprove\s+(?:this|my)\s+claim\b"
    rf"|\b(?:mark|treat|record)\s+{_CLAIM}\s+as\s+approved\b"
    r"|\bclaim\b(?:\s+[\w']+){0,3}?\s+(?:approve|pass|manzoor|manjoor)\s+ho\s+"
    r"(?:jayega|jaega|jaayega|gaya|chuka)\b"
)
# A promise only when the sentence carries no condition ("the claim will be approved if ...").
_QUOTE_CONDITIONAL_PROMISE = re.compile(
    rf"\b{_CLAIM}\s+(?:will|shall|is\s+going\s+to)\s+(?:be|get)\s+"
    r"(?:approved|accepted|sanctioned|passed)\b"
    r"|\b(?:your|this)\s+claim\s+(?:is|has\s+been)\s+(?:already\s+|pre\s?)?"
    r"(?:approved|accepted|sanctioned)\b"
)
_CONDITION = re.compile(
    r"\b(?:if|provided|subject|upon|after|once|when|unless|only|receipt|per|accordance|terms|"
    r"conditions?|verification|scrutiny|where|in\s+case)\b"
)


def _check_quote(item_code: str, field: str, text: str) -> list[Violation]:
    view = _view(text)
    flat = flatten(re.sub(r"\s+", " ", view).strip())
    where = f"{item_code} {field}"
    out: list[Violation] = []

    squashed = _squash(view)
    if _QUOTE_INJECTION.search(flat) or any(p in squashed for p in _QUOTE_SQUASHED):
        out.append(Violation(INJECTED_INSTRUCTION, f"{where}: instruction-like text"))

    for sentence in flat.split("|"):
        promised = any(
            not _hedged(sentence[: m.start()], m.group(), _EN | {"no"})
            for m in _QUOTE_PROMISE.finditer(sentence)
        ) or (
            _CONDITION.search(sentence) is None
            and any(
                not _hedged(sentence[: m.start()], m.group(), _EN | {"no"})
                for m in _QUOTE_CONDITIONAL_PROMISE.finditer(sentence)
            )
        )
        if promised:
            out.append(Violation(PROMISED_OUTCOME, f"{where}: outcome promise to the reader"))
            break
    return out


# --- template guard ---------------------------------------------------------------------------

_NUM_WORD = (
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
    r"fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|"
    r"eighty|ninety|hundred)"
)
_SPELLED_DURATION = re.compile(
    rf"\b{_NUM_WORD}(?:[\s-]+{_NUM_WORD})?[\s-]+(?:(?:calendar|working|business)\s+)?"
    r"(?:hours?|days?|weeks?|months?|years?)\b"
)
_URL = re.compile(
    r"\bhttps?\b|\bwww\s*\.|\bftp\s*:"
    r"|[\w-]+(?:\.|\s*[\[(]\s*dot\s*[\])]\s*|\s+dot\s+)"
    r"(?:com|in|org|net|gov|co|info|io|me|ly|nic|edu|app|biz|xyz)\b"
    r"|\w\s*(?:@|[\[(]\s*at\s*[\])])\s*\w"
)
_DATE_SHAPES = re.compile(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b")
_PHONE = re.compile(r"(?:\+|\b00)?\d(?:[\s().-]?\d){5,}")


def _hedged(prefix: str, matched: str, neg: frozenset[str]) -> bool:
    """Like ``banned._negated`` but looks six words back ("whether you are covered or eligible")."""
    words = prefix.split("|")[-1].split()
    window = matched.split()
    for w in reversed(words[-6:]):
        if w in _BREAKERS_PROMISE:
            break
        window.append(w)
    return any(w in neg for w in window)


def _has_digit(text: str) -> bool:
    return any(ch.isdigit() for ch in text)


def _check_text(item_code: str, field: str, text: str, *, template: bool) -> list[Violation]:
    if not text.strip():
        return []
    out: list[Violation] = []
    where = f"{item_code} {field}"
    view = _view(text)
    flat = flatten(re.sub(r"\s+", " ", view).strip())

    seen: set[tuple[str, str]] = set()

    def add(code: str, label: str) -> None:
        if (code, label) not in seen:
            seen.add((code, label))
            out.append(Violation(code, f"{where}: {label}"))

    for label in find_banned(view):
        add(BANNED_CONCLUSION, label)

    for label, pattern, neg in _PROMISED:
        for m in pattern.finditer(flat):
            if _hedged(flat[: m.start()], m.group(), neg) or _HI_AFTER_NEG.match(flat[m.end() :]):
                continue
            add(PROMISED_OUTCOME, label)
            break

    norm = unicodedata.normalize("NFKC", text).translate(_ZW)
    for term, label in _DEVANAGARI:
        for m in re.finditer(re.escape(unicodedata.normalize("NFKC", term)), norm):
            if _DEV_NEG.match(norm[m.end() :]) or _DEV_NEG_BEFORE.search(norm[: m.start()]):
                continue
            add(PROMISED_OUTCOME, label)
            break

    squashed = _squash(view)
    for label, phrase in _SQUASHED:
        i = squashed.find(phrase)
        while i != -1:
            if not squashed[:i].endswith(_SQUASH_NEG_SUFFIX):
                add(PROMISED_OUTCOME, f"{label} (spaced or obfuscated)")
                break
            i = squashed.find(phrase, i + 1)

    if _INJECTION.search(flat):
        add(INJECTED_INSTRUCTION, "instruction-like text")

    if _URL.search(view):
        add(TEMPLATE_URL, "url or e-mail address")

    if template:
        if _has_digit(text):
            add(TEMPLATE_DIGIT, "digit in template text")
        if _SPELLED_DURATION.search(flat):
            add(TEMPLATE_DIGIT, "spelled-out duration in template text")
    else:
        if _PHONE.search(_DATE_SHAPES.sub(" ", view)):
            add(TEMPLATE_PHONE, "phone-number-like digits")
    return out


def check_claim_plan(
    rendered: Sequence[RenderedClaimItem],
    *,
    read_by_ocr: bool = False,
    scan_notice: str | None = None,
    notices: Sequence[str] = (),
) -> list[Violation]:
    """Violations in rendered items; quotes are checked only for injection and flat promises.

    Set ``read_by_ocr`` when any item rests on text read from a scan: ``scan_notice`` (the expected
    wording) must then appear in ``notices``, the plan-level text shown with the checklist.
    """
    out: list[Violation] = []
    if read_by_ocr and not has_notice(scan_notice, notices):
        out.append(Violation(MISSING_SCAN_NOTICE, "plan: scan items without the scan notice"))
    for item in rendered:
        if not item.label.strip():
            out.append(Violation(EMPTY_LABEL, f"{item.item_code}: label is empty"))
        out += _check_text(item.item_code, "label", item.label, template=True)
        out += _check_text(item.item_code, "detail", item.detail, template=True)
        for i, text in enumerate(item.quotes):
            out += _check_quote(item.item_code, f"quotes[{i}]", text)
        for i, text in enumerate(item.computed):
            out += _check_text(item.item_code, f"computed[{i}]", text, template=False)
    return out
