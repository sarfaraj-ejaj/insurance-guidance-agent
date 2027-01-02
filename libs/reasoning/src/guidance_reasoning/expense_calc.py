"""Per-line outcomes, reason codes and figures for a hospital bill (Slice 10). No sentences.

Coverage needs a clause about the line's own category. A general (all categories) clause can add a
limit or co-payment to such a line but never makes a silent category covered or excluded.
"""

from decimal import ROUND_HALF_UP, Decimal
from typing import NamedTuple

from guidance_domain import (
    BillNote,
    BillNoteCode,
    CategoryLimit,
    Citation,
    ExpenseAssessment,
    ExpenseCategory,
    ExpenseLine,
    ExpenseReason,
    LimitBasis,
    LimitRule,
    LineResult,
    Outcome,
    PageQuality,
    PolicyTerm,
    SourceType,
    TermKind,
    TextSource,
)

from guidance_reasoning.amounts import copay_share
from guidance_reasoning.expense_figures import Reading, read_term
from guidance_reasoning.expense_terms import quotable

_PAISE = Decimal("0.01")
_LIMITS = Outcome.appears_covered_with_limits
_Read = list[tuple[PolicyTerm, Reading]]


class _Category(NamedTuple):
    """What the clauses say about one category, the same for all its lines."""

    outcome: Outcome
    reasons: list[ExpenseReason]
    terms: list[PolicyTerm]  # quoted beside every line
    caps: _Read
    copays: _Read


def _money(value: Decimal) -> Decimal:
    return value.quantize(_PAISE, rounding=ROUND_HALF_UP)


def _differ(read: _Read) -> bool:
    """Two verified clauses give two different figures (or a figure and "no limit")."""
    values: set[LimitRule | str] = set()
    for _, r in read:
        if r.nature == "no_limit":
            values.add("no_limit")
        elif r.rule is not None and r.rule.basis is not LimitBasis.not_computable:
            values.add(r.rule)
    return len(values) > 1


def _category(
    category: ExpenseCategory, read: _Read, unaccounted: list[PolicyTerm], unreadable: bool
) -> _Category:
    if category is ExpenseCategory.other:
        return _Category(Outcome.cannot_determine, [ExpenseReason.other_category], [], [], [])
    own = [(t, r) for t, r in read if t.category is category and r.nature != "none"]
    general = [(t, r) for t, r in read if t.category is None]
    covers = [(t, r) for t, r in own if r.nature in ("cover", "no_limit")]
    excludes = [(t, r) for t, r in own if r.nature == "exclusion"]
    own_caps = [(t, r) for t, r in own if r.nature in ("cap", "mixed")]
    own_copays = [(t, r) for t, r in own if r.nature in ("copay", "mixed")]
    caps = own_caps + [(t, r) for t, r in general if r.nature in ("cap", "mixed")]
    copays = own_copays + [(t, r) for t, r in general if r.nature in ("copay", "mixed")]
    supported = bool(covers or own_caps or own_copays)
    swept = [t for t in unaccounted if t.category in (None, category)]

    no_limits = [(t, r) for t, r in own if r.nature == "no_limit"]
    figures_differ = _differ(own_caps + no_limits) or (supported and _differ(copays))
    conflict = figures_differ or bool(excludes and supported)
    quoted = [t for t, _ in own]
    if supported:  # general limits and co-payments are quoted beside a supported line
        quoted += [t for t, r in general if r.nature in ("cap", "copay", "mixed")]

    if conflict or swept:
        reasons = [ExpenseReason.conflicting_clauses] if conflict else []
        if figures_differ:
            reasons.append(ExpenseReason.conflicting_figures)
        if swept:
            reasons.append(ExpenseReason.unaccounted_clause)
        shown = quoted + [t for t in swept if quotable(t.quote)]
        return _Category(Outcome.cannot_determine, reasons, shown, [], [])
    if excludes:
        return _Category(Outcome.appears_not_covered, [], quoted, [], [])
    if not supported:
        return _Category(Outcome.cannot_determine, [ExpenseReason.no_clause], quoted, [], [])

    reasons = [ExpenseReason.no_limit_stated] if no_limits else []
    if caps or copays:
        return _Category(_LIMITS, reasons, quoted, caps, copays)
    # A plain "covered" needs every page read and at least one clearly read clause.
    if unreadable:
        return _Category(Outcome.cannot_determine, [ExpenseReason.unreadable_pages], quoted, [], [])
    if all(t.quality is not PageQuality.good for t, _ in covers):
        return _Category(Outcome.cannot_determine, [ExpenseReason.poor_scan], quoted, [], [])
    return _Category(Outcome.appears_covered, reasons, quoted, [], [])


def _cap(
    info: _Category, category: ExpenseCategory, sum_insured: Decimal | None
) -> tuple[LimitRule, Decimal] | list[ExpenseReason]:
    """The one usable cap and its value in rupees, or why there is none."""
    unread = [r.reason for _, r in info.caps if r.reason is not None]
    if unread:
        return unread
    # A general cap is for the whole claim, so it is quoted and never applied to one category.
    if any(t.category is not category for t, _ in info.caps):
        return [ExpenseReason.figure_not_read]
    rule = info.caps[0][1].rule
    assert rule is not None  # a cap reading has a rule or a reason
    values = [rule.flat] if rule.flat is not None else []
    if rule.percent_of_sum_insured is not None:
        if sum_insured is None:
            return [ExpenseReason.sum_insured_unknown]
        values.append(sum_insured * rule.percent_of_sum_insured / 100)
    return rule, _money(min(values))


def _line(
    index: int,
    line: ExpenseLine,
    info: _Category,
    cap: tuple[LimitRule, Decimal] | list[ExpenseReason] | None,
    category_above: Decimal | None,
    deductible: bool,
) -> LineResult:
    reasons = list(info.reasons)
    limit_amount = above = percent = amount = None
    cap_share_unknown = False
    if isinstance(cap, list):
        reasons += cap
        cap_share_unknown = True
    elif cap is not None:
        rule, value = cap
        if rule.basis is LimitBasis.per_hospitalisation:
            cap_share_unknown = bool(category_above)
        elif line.days is None:
            reasons.append(ExpenseReason.figure_not_read)
            cap_share_unknown = True
        else:
            limit_amount = value * line.days
            above = max(_money(line.amount - limit_amount), Decimal("0.00"))

    if info.copays:
        unread = [r.reason for _, r in info.copays if r.reason is not None]
        if deductible:
            reasons.append(ExpenseReason.copay_omitted_deductible)
        elif unread:
            reasons += unread
        else:
            rule = info.copays[0][1].rule
            assert rule is not None
            percent = rule.percent_copay
            if cap_share_unknown:
                reasons.append(ExpenseReason.figure_not_read)
            else:
                share = copay_share(line.amount - (above or 0), percent)
                amount = share[1] if share else None

    return LineResult(
        index=index,
        category=line.category,
        amount=line.amount,
        days=line.days,
        outcome=info.outcome,
        reason_codes=list(dict.fromkeys(reasons)),
        limit_amount=limit_amount,
        above_limit=above,
        copay_percent=percent,
        copay_amount=amount,
        citation_ids=list(dict.fromkeys(t.citation_id for t in info.terms)),
    )


def assess(
    lines: list[ExpenseLine],
    terms: list[PolicyTerm],
    unaccounted: list[PolicyTerm],
    *,
    sum_insured: Decimal | None,
    unreadable: bool,
) -> ExpenseAssessment:
    """Decide and calculate every line from verified terms. ``None`` means not known."""
    if sum_insured is not None and not (sum_insured.is_finite() and sum_insured > 0):
        sum_insured = None
    read = [(t, read_term(t)) for t in terms]
    deductibles = [t for t in terms if t.kind is TermKind.deductible]

    infos: dict[ExpenseCategory, _Category] = {}
    caps: dict[ExpenseCategory, tuple[LimitRule, Decimal] | list[ExpenseReason] | None] = {}
    category_limits: list[CategoryLimit] = []
    above_category: dict[ExpenseCategory, Decimal] = {}
    for category in dict.fromkeys(line.category for line in lines):
        info = infos[category] = _category(category, read, unaccounted, unreadable)
        cap = caps[category] = _cap(info, category, sum_insured) if info.caps else None
        if isinstance(cap, tuple) and cap[0].basis is LimitBasis.per_hospitalisation:
            total = _money(sum((x.amount for x in lines if x.category is category), Decimal(0)))
            above = above_category[category] = max(total - cap[1], Decimal("0.00"))
            category_limits.append(
                CategoryLimit(
                    category=category,
                    total=total,
                    limit_amount=cap[1],
                    above_limit=above,
                    citation_ids=list(dict.fromkeys(t.citation_id for t, _ in info.caps)),
                )
            )

    results = [
        _line(
            i,
            line,
            infos[line.category],
            caps[line.category],
            above_category.get(line.category),
            bool(deductibles),
        )
        for i, line in enumerate(lines)
    ]

    notes: list[BillNote] = []
    noted: list[PolicyTerm] = []

    def note(code: BillNoteCode, about: list[PolicyTerm]) -> None:
        noted.extend(about)
        ids = list(dict.fromkeys(t.citation_id for t in about))
        notes.append(BillNote(code=code, citation_ids=ids))

    if copays := [t for t, r in read if r.nature in ("copay", "mixed")]:
        note(BillNoteCode.copay, copays)
    if deductibles:
        note(BillNoteCode.deductible, deductibles)
    if sum_insured is not None and sum((x.amount for x in lines), Decimal(0)) > sum_insured:
        note(BillNoteCode.sum_insured_exceeded, [])

    room = ExpenseCategory.room_rent
    room_over = bool(above_category.get(room)) or any(
        r.category is room and r.above_limit for r in results
    )
    if room_over:
        flag = ExpenseReason.proportionate_deduction_possible
        results = [
            r
            if r.category is room
            else r.model_copy(update={"reason_codes": [*r.reason_codes, flag]})
            for r in results
        ]
    proportionate = [t for t in terms if t.kind is TermKind.proportionate_deduction]
    if room_over or proportionate:
        note(BillNoteCode.proportionate_deduction, proportionate)
    if unreadable:
        note(BillNoteCode.unreadable_pages, [])
    if any(t.read_by is TextSource.ocr for t in [*terms, *unaccounted]):
        note(BillNoteCode.scanned_document, [])

    used = [t for info in infos.values() for t in info.terms] + noted
    citations = {
        t.citation_id: Citation(
            id=t.citation_id,
            source_type=SourceType.user_policy,
            quote=t.quote,
            passage_id=t.passage_id,
            page=t.page,
            read_by=t.read_by,
        )
        for t in used
    }
    return ExpenseAssessment(
        lines=results,
        category_limits=category_limits,
        bill_notes=notes,
        citations=list(citations.values()),
    )
