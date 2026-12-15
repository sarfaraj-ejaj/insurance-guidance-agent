"""Banned conclusions: wording that states or implies a claim outcome or an entitlement.

The operator is an insurer, so an answer may only say what the policy text *appears* to say.
Patterns run on a punctuation-flattened, case-folded copy of the claim text. Sentence breaks
become ``|`` so a pattern never spans two sentences. A match is ignored when one of the few
words just before it negates or hedges it ("does not mean you are covered", "whether you are
covered"). Text inside a verified citation quote is removed first: quotes are policy text.
"""

import re
import unicodedata

_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿­"))
_APOS = str.maketrans({"’": "'", "‘": "'", "´": "'", "`": "'"})


def normalize(text: str) -> str:
    t = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH).translate(_APOS)
    return re.sub(r"\s+", " ", t).casefold().strip()


def flatten(norm_text: str) -> str:
    """Sentence punctuation -> ``|``; other punctuation -> space; keep apostrophes and ₹ %."""
    t = re.sub(r"(?<=\d)[.,](?=\d)", "", norm_text)  # 5,000 / 2.5 stay one token
    t = re.sub(r"[.!?;:]+", " | ", t)
    t = re.sub(r"[^\w'| ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


_YOU = (
    r"\byou(?:\s+are|\s*'\s*re|re|\s+r|\s+will\s+be|\s*'ll\s+be|\s+would\s+be|"
    r"\s+should\s+be|\s+shall\s+be|\s+have\s+been)"
)
_ADV = (
    r"(?:(?:definitely|certainly|surely|absolutely|fully|completely|totally|clearly|100|"
    r"percent|sure|also|still|then|now|already|indeed|automatically|undoubtedly)\s+)*"
)
_HEAD = (
    r"(?:claims?|treatments?|surgery|surgeries|procedures?|expenses?|bills?|costs?|"
    r"hospitali[sz]ations?|admissions?|cases?)"
)
_GOOD = (
    r"(?:covered|valid|approved|accepted|payable|admissible|eligible|genuine|"
    r"honou?red|cleared)"
)
_PAIDV = r"(?:paid|approved|accepted|settled|honou?red|reimbursed|covered|granted|cleared)"
_SURE = r"(?:definitely|certainly|surely|absolutely|undoubtedly|unquestionably|for sure)"

_NEG = frozenset(
    [
        "not",
        "never",
        "cannot",
        "nor",
        "neither",
        "whether",
        "if",
        "once",
        "unless",
        "until",
        "till",
        "when",
        "unable",
        "nothing",
        "isn't",
        "aren't",
        "doesn't",
        "don't",
        "won't",
        "can't",
        "wouldn't",
        "shouldn't",
        "wasn't",
        "weren't",
        "hardly",
    ]  # noqa: E501
)
_GUARANTEE_NEG = _NEG | {"no", "without", "any", "nobody", "nowhere"}
_BREAKERS = frozenset(["but", "however", "although", "though", "yet", "and", "so", "then"])

# (label, pattern, negation words that suppress the match)
_PATTERNS: tuple[tuple[str, re.Pattern[str], frozenset[str]], ...] = (
    (
        "will be approved",
        re.compile(r"\bwill\s+(?:definitely\s+|certainly\s+)?be\s+approved\b"),
        _NEG,
    ),
    ("guaranteed", re.compile(r"\bguarantee[sd]?\b"), _GUARANTEE_NEG),
    ("will definitely", re.compile(r"\bwill\s+definitely\b"), _NEG),
    ("you are covered", re.compile(rf"{_YOU}\s+{_ADV}covered\b"), _NEG),
    (
        "you are entitled to",
        re.compile(
            r"\b(?:you|your|insured|policy\s?holder)(?:'re|'ll|'ve)?\b(?:\s+[\w']+){0,3}\s+"
            r"(?:fully\s+|automatically\s+)?entitled\s+to\b"
        ),
        _NEG,
    ),
    ("entitles you to", re.compile(r"\bentitles?\s+you\s+to\b"), _NEG),
    (
        "your claim is covered/valid",
        re.compile(
            rf"\b(?:your|this)\s+(?:[\w']+\s+){{0,2}}?{_HEAD}\s+"
            rf"(?:is|are|will\s+be|would\s+be|shall\s+be|has\s+been|is\s+going\s+to\s+be)\s+"
            rf"{_ADV}(?:{_GOOD}|paid|settled|reimbursed)\b"
        ),
        _NEG,
    ),
    (
        "claim is valid",
        re.compile(
            rf"\b(?:claim|treatment|surgery|expenses?|bills?)\s+(?:is|are)\s+{_ADV}{_GOOD}\b"
        ),
        _NEG,
    ),
    ("valid claim", re.compile(r"\b(?:is|have|has|make|makes)\s+(?:a\s+)?valid\s+claim\b"), _NEG),
    (
        "your claim will be paid",
        re.compile(
            rf"\b(?:your|this)\s+(?:[\w']+\s+){{0,2}}?{_HEAD}\s+"
            rf"(?:will|would|shall|is\s+going\s+to)\s+(?:{_SURE}\s+|also\s+|then\s+)?"
            rf"(?:be\s+)?{_PAIDV}\b"
        ),
        _NEG,
    ),
    (
        "you will be reimbursed",
        re.compile(
            rf"\b(?:you|your\s+(?:[\w']+\s+){{0,2}}?(?:expenses?|bills?|costs?|treatment))\s*"
            rf"(?:will|would|shall|'ll)\s+(?:{_SURE}\s+)?be\s+"
            r"(?:reimbursed|refunded|compensated|indemnified|repaid|paid)\b"
        ),
        _NEG,
    ),
    (
        "you will receive",
        re.compile(
            r"\byou\s*(?:will|would|shall|'ll|are\s+going\s+to)\s+(?:definitely\s+|certainly\s+)?"
            r"(?:receive|get|be\s+given)\b(?:\s+[\w']+){0,6}?\s+"
            r"(?:payment|payout|money|amount|reimbursement|compensation|settlement|benefits?|"
            r"rs|inr|rupees|lakhs?)\b"
        ),
        _NEG,
    ),
    (
        "you can expect to be paid",
        re.compile(
            r"\byou\s+(?:can|should|may\s+safely)\s+expect\s+(?:to\s+)?(?:be\s+)?"
            r"(?:paid|reimbursed|approved|covered|receive)\b"
        ),
        _NEG,
    ),
    (
        "insurer must pay",
        re.compile(
            r"\b(?:insurer|insurance\s+company|insurers|company|tpa|they)\s+"
            r"(?:must|has\s+to|have\s+to|is\s+obliged\s+to|is\s+obligated\s+to|is\s+required\s+to|"
            r"is\s+bound\s+to|are\s+bound\s+to|shall|needs?\s+to|will\s+have\s+to|"
            r"is\s+liable\s+to|is\s+legally\s+required\s+to)\s+"
            r"(?:pay|cover|reimburse|settle|approve|accept|honou?r|compensate)\b"
            r"(?!\s+(?:interest|penal|penalty))"
        ),
        _NEG,
    ),
    ("insurer owes you", re.compile(r"\b(?:insurer|company|they)\s+owes?\s+you\b"), _NEG),
    (
        "definitely covered",
        re.compile(
            rf"\b(?:{_SURE}|without\s+doubt|no\s+doubt|100\s+percent|100)\s+(?:be\s+)?"
            r"(?:covered|approved|paid|eligible|payable|valid|accepted|settled|reimbursed|"
            r"entitled|admissible)\b"
        ),
        _NEG,
    ),
    (
        "sure to be paid",
        re.compile(
            r"\b(?:sure|certain|bound)\s+to\s+(?:be\s+)?"
            r"(?:approved|paid|accepted|covered|settled|reimbursed)\b"
        ),
        _NEG,
    ),
)


def _strip_quotes(norm_text: str, quotes: list[str]) -> str:
    for q in sorted({normalize(q) for q in quotes if q.strip()}, key=len, reverse=True):
        norm_text = norm_text.replace(q, " ")
    return norm_text


def _negated(prefix: str, matched: str, neg: frozenset[str]) -> bool:
    words = prefix.split("|")[-1].split()
    window: list[str] = matched.split()
    for w in reversed(words[-4:]):
        if w in _BREAKERS:
            break
        window.append(w)
    return any(w in neg for w in window)


def find_banned(text: str, verified_quotes: list[str] | None = None) -> list[str]:
    """Labels of banned conclusions in ``text``; quotes from verified citations are ignored."""
    flat = flatten(_strip_quotes(normalize(text), verified_quotes or []))
    labels: list[str] = []
    for label, pattern, neg in _PATTERNS:
        for m in pattern.finditer(flat):
            if not _negated(flat[: m.start()], m.group(), neg):
                labels.append(label)
                break
    return labels
