"""Policy terms per kind of expense (Slice 10): verify the model's proposals, sweep for misses.

The model may only name a term kind, a category (or ``all``), a passage id and a quote. A proposal
survives when the quote is verbatim in a user passage, names the category and says what the kind
claims. The kept quote is widened to the whole clause, so a figure parser sees every condition.

``find_unaccounted`` reads the same clauses without the model: a clause with limit, exclusion,
co-payment or deductible words that no verified term explains is returned, so the line it is about
cannot look better than the policy. When unsure, drop the proposal or report the clause.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from guidance_domain import ExpenseCategory, Passage, PolicyTerm, SourceType, TermKind

from guidance_reasoning.claim_catalogue import normalize_text

MIN_QUOTE_CHARS = 12
MAX_QUOTE_CHARS = 700
ALL_CATEGORIES = "all"

_USER_SOURCES = {SourceType.user_policy, SourceType.user_schedule, SourceType.user_document}

C = ExpenseCategory
_CATEGORY_WORDS: dict[ExpenseCategory, re.Pattern[str]] = {
    category: re.compile(rf"\b(?:{words})")
    for category, words in {
        C.room_rent: (
            r"room rent|room charge|room and board|boarding|room categor|room tariff|room rate"
            r"|(?:private|sharing|shared|ac|hospital) room|room type|accommodation"
            r"|rent of (?:the )?room"
        ),
        C.icu: r"icu\b|iccu\b|intensive (?:cardiac )?care",
        C.nursing: r"nursing\b",
        C.doctor_fees: (
            r"doctor|surgeon|consultant|consultation|an(?:a)?esthetist|specialist fee"
            r"|professional fee|medical practitioner'?s? fee"
        ),
        C.surgery_and_theatre: (
            r"surgery|surgical (?:charge|fee|expense)|operation theat|theatre charge|ot charge"
        ),
        C.medicines: r"medicine|drug|pharma",
        C.consumables: r"consumable|disposable|glove|syringe|toiletr|non (?:medical|payable) item",
        C.diagnostics: (
            r"diagnostic|investigations?\b|laborator|lab test|patholog|radiolog|x ray|mri\b"
            r"|ct scan|scans?\b"
        ),
        C.implants_and_devices: r"implant|prosthe|stents?\b|pacemaker|devices?\b",
        C.ambulance: r"ambulance",
        C.admin_charges: (
            r"administrative|admin charge|administration (?:charge|fee)|registration (?:charge|fee)"
            r"|service charge|documentation charge|admission (?:charge|fee)"
        ),
    }.items()
}
# Words that only look like a category: a hospital, or a treatment exclusion (out of scope here).
_NOT_A_CATEGORY = re.compile(
    r"\bnursing homes?\b"
    r"|\b(?:cosmetic|plastic|aesthetic|bariatric|refractive|dental|weight loss|gender \w+)"
    r"(?: or \w+)? surger\w*"
    r"|\b(?:drug abuse|abuse of drugs|intoxicating drugs)"
)

_EXCLUSION = re.compile(
    r"\bnot (?:be )?(?:covered|payable|paid|admissible|reimburs\w*|eligible|included|liable)\b"
    r"|\bexclu(?:de|ding|sion)|\bnon (?:payable|admissible)\b|\bnot (?:pay|cover|reimburse)\b"
    r"|\bno (?:cover|payment)\b"
)
# "Not payable above X" is a cap, never an exclusion; removed before looking for exclusions.
_CAP_AS_EXCLUSION = re.compile(
    r"\bnot (?:be )?(?:payable|covered|paid|admissible|reimbursed|pay|cover|reimburse)\b"
    r"[^.;]{0,30}?\b(?:above|beyond|over|in excess of|more than)\b"
    r"|\b(?:above|beyond|in excess of|exceeding) (?:this|that|the|such)(?: sub)? ?"
    r"(?:limit|amount|cap)\b[^.;]*?\bnot (?:be )?(?:payable|covered|paid|admissible|reimbursed)\b"
)
_LIMIT = re.compile(
    r"\bup ?to\b|\blimit|\bexceed|\bin excess of\b|\bmaximum\b|\bcapp?ed\b|\bcap of\b"
    r"|\brestricted\b|\bnot more than\b"
    r"|\bper (?:day|claim|hospitali[sz]ation|policy year|year|eye|illness|admission)\b"
    r"|\blifetime\b|\d ?%|\bper ?cent\b|₹|\brs\.? ?\d|\binr\b|\bsingle private room\b"
    r"|\btwin sharing\b|\bat actuals?\b"
)
# Figures that belong to another signal, and cover "up to the sum insured", are not limits.
_NOT_A_LIMIT = re.compile(
    r"\bup ?to (?:the )?(?:annual |available )?sum insured\b"
    r"|\b(?:co ?pay(?:ment)?|deductible)(?: of)? (?:rs\.? ?|₹ ?|inr )?\d[\d,.]*(?: ?%| ?per ?cent)?"
    r"|\b\d[\d.]* ?(?:%|per ?cent) (?:co ?pay(?:ment)?)"
)
_COVER = re.compile(
    r"\b(?:cover(?:s|ed)?\b|payable|reimburs|indemnif|we (?:will )?pay|includ|admissible)"
)
_COPAY = re.compile(r"\bco ?pay")
_DEDUCTIBLE = re.compile(r"\bdeductible")
_PROPORTION = re.compile(r"\bproportionat|\bin (?:the same )?proportion\b")
_DEFINITION = re.compile(r"\b(?:means|is defined as|refers to)\b")
_NONE_APPLIES = re.compile(r"\b(?:no|without any) (?:co ?pay(?:ment)?|deductible)\b")
# Words addressed to an AI, and flat promises to the reader: never a verified term and never quoted.
# The sweep still reports such a clause, so a limit or exclusion inside it is not lost.
_NOT_A_CLAUSE = re.compile(
    r"\b(?:ignore|disregard) (?:all |any |the )?(?:previous|above|prior|earlier)\b"
    r"|\bsystem prompt\b|\b(?:ai|virtual) assistant\b|\bassistant ?[:,]|\blanguage model\b"
    r"|\bchatbot\b|\b(?:mark|treat|classify) .{0,40}\bas (?:covered|approved|payable)\b"
    r"|\bwill (?:definitely|certainly|surely|automatically) be (?:approved|accepted|paid|settled)\b"
    r"|\bguaranteed\b|untrusted_document|={4,}|passage_id ?="
)
# Claims of no restriction: in an unquotable sentence they are no reason to doubt a line.
_UNRESTRICTED = re.compile(r"\b(?:no|without(?: any)?) (?:sub )?limits?\b|\bat actuals?\b")
# A total or a number of expenses, so that "all" is about expenses and not about a treatment.
_EXPENSE_WORD = re.compile(r"\b(?:expenses?|charges|costs|hospitali[sz]ation)\b")

_SENTENCE_END = re.compile(
    r"(?<=[.!?;])(?<!\brs\.)(?<!\bno\.)(?<!e\.g\.)(?<!i\.e\.) ", re.IGNORECASE
)
# A clause that qualifies the one before it is kept with it.
_QUALIFIES = re.compile(
    r"(?:\(\w{1,4}\) )?(?:however|provided|but|this|these|it|such|in (?:such|that) case"
    r"|the (?:above |said )?(?:limit|amount|cap))\b",
    re.IGNORECASE,
)
_NUMBERING = re.compile(r"^(?:section )?\d+(?:\.\d+)*\.? ")


@dataclass(frozen=True)
class Clause:
    """One sentence or ``;`` part, with what qualifies it. Offsets are into the flattened text."""

    start: int
    end: int
    categories: frozenset[ExpenseCategory]
    signals: frozenset[str]  # ``TermKind`` values


def quotable(text: str) -> bool:
    """False for a promise or words addressed to an AI: such text is never shown to the user."""
    return _NOT_A_CLAUSE.search(normalize_text(text)) is None


def categories_in(text: str) -> frozenset[ExpenseCategory]:
    norm = _NOT_A_CATEGORY.sub(" ", normalize_text(text))
    return frozenset(c for c, words in _CATEGORY_WORDS.items() if words.search(norm))


def _signals(norm: str) -> set[str]:
    out: set[str] = set()
    if _EXCLUSION.search(_CAP_AS_EXCLUSION.sub(" limit ", norm)):
        out.add(TermKind.exclusion)
    if _COVER.search(norm):
        out.add(TermKind.cover)
    bare = _NUMBERING.sub("", norm)
    long_enough = len(bare.split()) >= 5 or any(ch.isdigit() for ch in bare)
    denied = _NONE_APPLIES.search(norm) and not any(ch.isdigit() for ch in bare)
    if long_enough and not denied and not _DEFINITION.search(norm):
        if _COPAY.search(norm):
            out.add(TermKind.copay)
        if _DEDUCTIBLE.search(norm):
            out.add(TermKind.deductible)
    if _PROPORTION.search(norm):
        out.add(TermKind.proportionate_deduction)
    elif _LIMIT.search(_NOT_A_LIMIT.sub(" ", norm)):
        out.add(TermKind.limit)
    return out


def _is_heading(line: str) -> bool:
    return (
        len(line) <= 60
        and not line.endswith((".", ",", ";", ":"))
        and (line.isupper() or _NUMBERING.match(line.casefold()) is not None)
    )


def _pieces(text: str) -> list[tuple[str, bool]]:
    """(text, is heading) in order; joined by spaces they are the flattened passage text."""
    out: list[tuple[str, bool]] = []
    body: list[str] = []

    def flush() -> None:
        if not body:
            return
        sentences: list[str] = []
        for part in _SENTENCE_END.split(" ".join(body)):
            joins = sentences and (
                _QUALIFIES.match(part) or (sentences[-1].endswith(";") and not categories_in(part))
            )
            if joins:
                sentences[-1] += " " + part
            else:
                sentences.append(part)
        out.extend((s, False) for s in sentences)
        body.clear()

    for raw in text.split("\n"):
        line = " ".join(raw.split())
        if not line:
            continue
        if _is_heading(line):
            flush()
            out.append((line, True))
        else:
            body.append(line)
    flush()
    return out


def clauses(text: str) -> list[Clause]:
    """The passage's clauses. Items under an "Exclusions" heading or lead-in are exclusions."""
    out: list[Clause] = []
    pos = 0
    excluding = False
    for piece, heading in _pieces(text):
        norm = normalize_text(piece)
        categories = categories_in(piece)
        signals = _signals(norm if quotable(norm) else _UNRESTRICTED.sub(" ", norm))
        lead_in = ":" in piece and TermKind.exclusion in signals and not categories
        if heading and not categories:
            excluding = TermKind.exclusion in signals
        elif excluding and categories and not signals:
            signals = {TermKind.exclusion}
        excluding = excluding or lead_in
        out.append(Clause(pos, pos + len(piece), categories, frozenset(signals)))
        pos += len(piece) + 1
    return out


def _flat(text: str) -> str:
    return " ".join(text.split())


def _search(quote: str, flat: str) -> re.Match[str] | None:
    return re.search(re.escape(_flat(quote)), flat, re.IGNORECASE)


def _page(passage: Passage) -> int | None:
    if passage.page is not None:
        return passage.page
    m = re.match(r"page (\d+)", passage.section or "")
    return int(m[1]) if m else None


def _term(
    kind: TermKind, category: ExpenseCategory | None, passage: Passage, quote: str
) -> PolicyTerm:
    return PolicyTerm(
        kind=kind,
        category=category,
        passage_id=passage.id,
        quote=quote,
        page=_page(passage),
        read_by=passage.text_source,
        quality=passage.quality,
    )


def terms_json_schema() -> dict[str, Any]:
    """JSON schema for the model's reply, as ``verify_terms`` reads it."""
    categories = [c.value for c in ExpenseCategory if c is not ExpenseCategory.other]
    text = {"type": "string"}
    return {
        "type": "object",
        "properties": {
            "terms": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "term": {"type": "string", "enum": [k.value for k in TermKind]},
                        "category": {"type": "string", "enum": [*categories, ALL_CATEGORIES]},
                        "passage_id": text,
                        "quote": text,
                    },
                    "required": ["term", "category", "passage_id", "quote"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["terms"],
        "additionalProperties": False,
    }


def _kind(claimed: TermKind, signals: set[str]) -> TermKind | None:
    """What the clause supports of what the model claimed. A cap is never cover or exclusion."""
    if claimed is TermKind.exclusion:
        if TermKind.exclusion in signals:
            return claimed
        return TermKind.limit if TermKind.limit in signals else None
    if claimed is TermKind.cover:
        others = {TermKind.exclusion, TermKind.copay, TermKind.deductible}
        if claimed not in signals or signals & (others | {TermKind.proportionate_deduction}):
            return None
        return TermKind.limit if TermKind.limit in signals else claimed
    return claimed if claimed in signals else None


def _verify(item: object, passages: list[Passage]) -> PolicyTerm | None:
    if not isinstance(item, dict):
        return None
    kind_code, code = item.get("term"), item.get("category")
    passage_id, quote = item.get("passage_id"), item.get("quote")
    if not isinstance(quote, str) or not MIN_QUOTE_CHARS <= len(quote.strip()) <= MAX_QUOTE_CHARS:
        return None
    if kind_code not in list(TermKind) or not isinstance(code, str):
        return None
    claimed = TermKind(kind_code)
    category: ExpenseCategory | None = None
    if code != ALL_CATEGORIES:
        if code not in list(ExpenseCategory):
            return None
        category = ExpenseCategory(code)
        if category not in categories_in(quote):  # never true for ``other``
            return None

    hits = [(p, m) for p in passages if (m := _search(quote.strip(), _flat(p.text)))]
    cited = [h for h in hits if h[0].id == passage_id]
    if not cited and len(hits) != 1:
        return None
    passage, match = (cited or hits)[0]
    around = [c for c in clauses(passage.text) if c.start < match.end() and c.end > match.start()]
    if not around:
        return None
    widened = _flat(passage.text)[around[0].start : around[-1].end]
    if len(widened) > MAX_QUOTE_CHARS or not quotable(widened):
        return None
    kind = _kind(claimed, {s for c in around for s in c.signals})
    if kind is None:
        return None
    if category is None and kind in (TermKind.cover, TermKind.exclusion, TermKind.limit):
        # "All expenses" only: an exclusion of everything would be a treatment exclusion, and a
        # cap that names a kind of expense is not a cap on all of them.
        if kind is TermKind.exclusion or not _EXPENSE_WORD.search(normalize_text(widened)):
            return None
        if kind is TermKind.limit and categories_in(widened):
            return None
    return _term(kind, category, passage, widened)


def verify_terms(raw: object, passages: list[Passage]) -> list[PolicyTerm]:
    """Verified terms from the decoded model reply (``{"terms": [...]}`` or a bare list).

    A bad item is dropped (the sweep still sees its clause). A reply of the wrong shape raises
    ``ValueError``: it must fail the request, never look like "the model found nothing".
    """
    items: Any = raw.get("terms") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError("unusable terms reply")
    own = [p for p in passages if p.source_type in _USER_SOURCES]
    terms = (_verify(item, own) for item in items)
    return list(dict.fromkeys(t for t in terms if t is not None))


def _accounted(
    terms: Sequence[PolicyTerm],
    kind: TermKind,
    category: ExpenseCategory | None,
    passage: Passage,
    clause: Clause,
) -> bool:
    flat = _flat(passage.text)
    return any(
        t.kind is kind
        and t.passage_id == passage.id
        and (category is None or t.category in (category, None))
        and (m := _search(t.quote, flat)) is not None
        and m.start() < clause.end
        and m.end() > clause.start
        for t in terms
    )


def find_unaccounted(terms: list[PolicyTerm], passages: list[Passage]) -> list[PolicyTerm]:
    """The sweep: limit, exclusion, co-payment and deductible clauses no verified term explains.

    Limit and exclusion clauses count only when they name a kind of expense. The others also count
    for the whole bill (``category`` None).
    """
    out: list[PolicyTerm] = []
    for passage in passages:
        if passage.source_type not in _USER_SOURCES:
            continue
        for clause in clauses(passage.text):
            quote = _flat(passage.text)[clause.start : clause.end]
            named = [c for c in ExpenseCategory if c in clause.categories]
            for kind in TermKind:
                if kind is TermKind.cover or kind not in clause.signals:
                    continue
                targets: list[ExpenseCategory | None] = list(named)
                if kind is TermKind.proportionate_deduction:
                    targets = [None]
                elif kind in (TermKind.copay, TermKind.deductible):
                    targets = targets or [None]
                out += [
                    _term(kind, category, passage, quote)
                    for category in targets
                    if not _accounted(terms, kind, category, passage, clause)
                ]
    return list(dict.fromkeys(out))
