from decimal import Decimal

from guidance_domain import (
    BillNoteCode,
    ExpenseAssessment,
    ExpenseCategory,
    ExpenseLine,
    ExpenseReason,
    LineResult,
    Outcome,
    PageQuality,
    PolicyTerm,
    SourceType,
    TermKind,
    TextSource,
)
from guidance_reasoning.expense_calc import assess

D = Decimal
C = ExpenseCategory
K = TermKind
R = ExpenseReason
LIMITS = Outcome.appears_covered_with_limits
CD = Outcome.cannot_determine
SI = D(500000)


def term(
    kind: TermKind,
    category: ExpenseCategory | None,
    quote: str,
    *,
    ocr: bool = False,
    quality: PageQuality = PageQuality.good,
) -> PolicyTerm:
    return PolicyTerm(
        kind=kind,
        category=category,
        passage_id="p1",
        quote=quote,
        page=2,
        read_by=TextSource.ocr if ocr else TextSource.text_layer,
        quality=quality,
    )


def line(category: ExpenseCategory, amount: str, days: int | None = None) -> ExpenseLine:
    return ExpenseLine(category=category, amount=D(amount), days=days)


def run(
    lines: list[ExpenseLine],
    terms: list[PolicyTerm],
    unaccounted: list[PolicyTerm] | None = None,
    sum_insured: Decimal | None = SI,
    unreadable: bool = False,
) -> ExpenseAssessment:
    return assess(lines, terms, unaccounted or [], sum_insured=sum_insured, unreadable=unreadable)


def notes(result: ExpenseAssessment) -> set[BillNoteCode]:
    return {n.code for n in result.bill_notes}


def no_figures(result: LineResult) -> bool:
    return (
        result.limit_amount is None
        and result.above_limit is None
        and result.copay_percent is None
        and result.copay_amount is None
    )


ROOM = line(C.room_rent, "24000", 3)
MEDS = line(C.medicines, "10000")
ROOM_PCT = term(K.limit, C.room_rent, "Room rent up to 1% of the sum insured per day.")
ROOM_FLAT = term(K.limit, C.room_rent, "Room rent up to ₹5,000 per day.")
MEDS_COVER = term(K.cover, C.medicines, "Medicines are covered.")
COPAY = term(K.copay, None, "A co-payment of 20% applies to every claim.")


def test_plan_example() -> None:
    result = run([ROOM], [ROOM_PCT])
    got = result.lines[0]
    assert got.outcome is LIMITS
    assert (got.limit_amount, got.above_limit) == (D(15000), D(9000))
    assert got.citation_ids == [ROOM_PCT.citation_id]
    cite = result.citations[0]
    assert (cite.id, cite.quote, cite.passage_id, cite.page) == (
        ROOM_PCT.citation_id,
        ROOM_PCT.quote,
        "p1",
        2,
    )
    assert cite.source_type is SourceType.user_policy
    assert result.disclaimer == "" and result.notices == [] and got.texts == []


def test_below_cap_and_paise_rounding() -> None:
    result = run([line(C.room_rent, "100", 3)], [ROOM_PCT], sum_insured=D("333333"))
    assert result.lines[0].limit_amount == D("9999.99")
    assert result.lines[0].above_limit == D(0)


def test_lower_of_two() -> None:
    both = term(
        K.limit,
        C.room_rent,
        "Room rent up to 1% of sum insured or ₹4,000 per day, whichever is lower.",
    )
    assert run([ROOM], [both]).lines[0].limit_amount == D(12000)
    assert run([ROOM], [both], sum_insured=D(200000)).lines[0].limit_amount == D(6000)


def test_sum_insured_unknown() -> None:
    got = run([ROOM], [ROOM_PCT], sum_insured=None).lines[0]
    assert got.outcome is LIMITS and no_figures(got)
    assert got.reason_codes == [R.sum_insured_unknown]


def test_unreadable_figure_keeps_outcome() -> None:
    cases = [
        ("Room rent up to ₹5,000 per day in metro cities.", R.conditions),
        ("Room rent up to ₹5,000 per policy year.", R.period_limit),
        ("Room rent is limited to a single private room.", R.room_type),
        ("Room rent is subject to a limit.", R.conditions),
        ("Room rent is capped.", R.figure_not_read),
    ]
    for quote, reason in cases:
        got = run([ROOM], [term(K.limit, C.room_rent, quote)]).lines[0]
        assert got.outcome is LIMITS and no_figures(got), quote
        assert got.reason_codes == [reason], quote


def test_ocr_gives_no_figure() -> None:
    result = run([ROOM], [term(K.limit, C.room_rent, ROOM_FLAT.quote, ocr=True)])
    assert result.lines[0].reason_codes == [R.scanned_text]
    assert no_figures(result.lines[0])
    assert notes(result) == {BillNoteCode.scanned_document}


def test_one_unread_clause_blocks_the_figure() -> None:
    other = term(K.limit, C.room_rent, "Room rent up to ₹8,000 per day in metro cities.")
    got = run([ROOM], [ROOM_FLAT, other]).lines[0]
    assert got.outcome is LIMITS and no_figures(got)
    assert len(got.citation_ids) == 2


def test_per_hospitalisation_is_per_category() -> None:
    cap = term(K.limit, C.medicines, "Medicines up to ₹15,000 per hospitalisation.")
    result = run([MEDS, MEDS], [cap])
    (limit,) = result.category_limits
    assert (limit.category, limit.total, limit.limit_amount, limit.above_limit) == (
        C.medicines,
        D(20000),
        D(15000),
        D(5000),
    )
    assert limit.citation_ids == [cap.citation_id]
    assert all(x.outcome is LIMITS and no_figures(x) for x in result.lines)
    assert len(result.citations) == 1


def test_per_day_cap_on_category_without_days() -> None:
    got = run([MEDS], [term(K.limit, C.medicines, "Medicines up to ₹500 per day.")]).lines[0]
    assert got.reason_codes == [R.figure_not_read] and no_figures(got)


def test_cover_and_exclusion_conflict() -> None:
    no = term(K.exclusion, C.medicines, "Medicines are not payable.")
    for other in (MEDS_COVER, term(K.limit, C.medicines, "Medicines up to ₹5,000 per claim.")):
        result = run([MEDS], [other, no])
        got = result.lines[0]
        assert got.outcome is CD
        assert got.reason_codes == [R.conflicting_clauses]
        assert set(got.citation_ids) == {other.citation_id, no.citation_id}
        assert result.category_limits == []


def test_two_different_figures_are_cannot_determine() -> None:
    other = term(K.limit, C.room_rent, "Room rent up to ₹8,000 per day.")
    got = run([ROOM], [ROOM_FLAT, other]).lines[0]
    assert got.outcome is CD and no_figures(got)
    assert got.reason_codes == [R.conflicting_clauses, R.conflicting_figures]
    assert set(got.citation_ids) == {ROOM_FLAT.citation_id, other.citation_id}


def test_no_limit_against_a_figure_conflicts() -> None:
    free = term(K.limit, C.room_rent, "There is no limit on room rent.")
    assert run([ROOM], [ROOM_FLAT, free]).lines[0].outcome is CD


def test_same_figure_twice_is_fine() -> None:
    again = term(K.limit, C.room_rent, "Room rent: Rs. 5,000/- a day.")
    assert run([ROOM], [ROOM_FLAT, again]).lines[0].limit_amount == D(15000)


def test_two_copay_figures_conflict() -> None:
    other = term(K.copay, C.medicines, "A co-payment of 10% applies to medicines.")
    assert run([MEDS], [MEDS_COVER, COPAY, other]).lines[0].outcome is CD


def test_exclusion_only() -> None:
    no = term(K.exclusion, C.consumables, "Consumables are not payable.")
    got = run([line(C.consumables, "900")], [no, COPAY]).lines[0]
    assert got.outcome is Outcome.appears_not_covered
    assert got.citation_ids == [no.citation_id] and no_figures(got)


def test_excess_wording_labelled_exclusion_is_a_cap() -> None:
    cap = term(K.exclusion, C.room_rent, "Room rent above ₹5,000 per day is not payable.")
    got = run([ROOM], [cap]).lines[0]
    assert got.outcome is LIMITS and got.above_limit == D(9000)


def test_cap_labelled_cover_is_not_a_clear_cover() -> None:
    cap = term(K.cover, C.room_rent, "Room rent is covered up to ₹5,000 per day.")
    assert run([ROOM], [cap]).lines[0].outcome is LIMITS


def test_plain_cover_and_no_limit() -> None:
    assert run([MEDS], [MEDS_COVER]).lines[0].outcome is Outcome.appears_covered
    full = term(K.cover, C.medicines, "Medicines are covered up to the sum insured.")
    assert run([MEDS], [full]).lines[0].outcome is Outcome.appears_covered
    free = term(K.limit, C.medicines, "Medicines are paid at actuals.")
    got = run([MEDS], [free]).lines[0]
    assert got.outcome is Outcome.appears_covered
    assert got.reason_codes == [R.no_limit_stated] and no_figures(got)


def test_silent_and_other() -> None:
    result = run([MEDS, line(C.other, "5")], [COPAY, ROOM_FLAT])
    assert [x.reason_codes for x in result.lines] == [[R.no_clause], [R.other_category]]
    assert all(x.outcome is CD and x.citation_ids == [] for x in result.lines)


def test_general_exclusion_and_cover_decide_nothing() -> None:
    general = [
        term(K.cover, None, "All necessary expenses are covered."),
        term(K.exclusion, None, "Cosmetic treatment is not payable."),
    ]
    assert run([MEDS], general).lines[0].reason_codes == [R.no_clause]


def test_general_limit_is_quoted_not_computed() -> None:
    general = term(K.limit, None, "All expenses are limited to ₹50,000 per claim.")
    result = run([MEDS], [MEDS_COVER, general])
    assert result.lines[0].outcome is LIMITS and no_figures(result.lines[0])
    assert result.category_limits == []
    assert general.citation_id in result.lines[0].citation_ids


def test_unaccounted_clause() -> None:
    swept = term(K.limit, C.medicines, "Medicines have a sub-limit.")
    result = run([MEDS, ROOM], [MEDS_COVER, ROOM_FLAT], [swept])
    assert result.lines[0].outcome is CD
    flag = R.proportionate_deduction_possible  # the room line is above its cap
    assert result.lines[0].reason_codes == [R.unaccounted_clause, flag]
    assert swept.citation_id in result.lines[0].citation_ids
    assert result.lines[1].outcome is LIMITS
    everything = term(K.exclusion, None, "Some items are not payable.")
    assert run([ROOM], [ROOM_FLAT], [everything]).lines[0].outcome is CD


def test_unreadable_pages_and_poor_scan() -> None:
    result = run([MEDS, ROOM], [MEDS_COVER, ROOM_FLAT], unreadable=True)
    assert result.lines[0].outcome is CD
    flag = R.proportionate_deduction_possible
    assert result.lines[0].reason_codes == [R.unreadable_pages, flag]
    assert result.lines[1].outcome is LIMITS
    assert BillNoteCode.unreadable_pages in notes(result)
    poor = term(K.cover, C.medicines, "Medicines are covered.", quality=PageQuality.poor)
    assert run([MEDS], [poor]).lines[0].reason_codes == [R.poor_scan]


def test_copay_on_line() -> None:
    result = run([MEDS], [MEDS_COVER, COPAY])
    got = result.lines[0]
    assert got.outcome is LIMITS
    assert (got.copay_percent, got.copay_amount) == (D(20), D("2000.00"))
    assert notes(result) == {BillNoteCode.copay}


def test_copay_after_amount_above_limit() -> None:
    got = run([ROOM], [ROOM_FLAT, COPAY]).lines[0]
    assert (got.above_limit, got.copay_amount) == (D(9000), D("3000.00"))


def test_copay_amount_unknown_when_cap_share_unknown() -> None:
    cap = term(K.limit, C.medicines, "Medicines up to ₹5,000 per claim.")
    got = run([MEDS], [cap, COPAY]).lines[0]
    assert (got.copay_percent, got.copay_amount) == (D(20), None)
    got = run([ROOM], [ROOM_PCT, COPAY], sum_insured=None).lines[0]
    assert (got.copay_percent, got.copay_amount) == (D(20), None)


def test_conditional_copay_has_no_figure() -> None:
    cond = term(K.copay, None, "A co-payment of 20% applies to persons aged above 60.")
    got = run([MEDS], [MEDS_COVER, cond]).lines[0]
    assert got.outcome is LIMITS and no_figures(got)
    assert got.reason_codes == [R.conditions]


def test_deductible_omits_copay() -> None:
    ded = term(K.deductible, None, "A deductible of ₹25,000 applies.")
    result = run([MEDS], [MEDS_COVER, COPAY, ded])
    got = result.lines[0]
    assert no_figures(got) and got.reason_codes == [R.copay_omitted_deductible]
    assert notes(result) == {BillNoteCode.copay, BillNoteCode.deductible}
    assert ded.citation_id in {c.id for c in result.citations}


def test_proportionate_deduction_note() -> None:
    prop = term(K.proportionate_deduction, None, "Other charges are reduced proportionately.")
    result = run([ROOM, MEDS], [ROOM_FLAT, MEDS_COVER, prop])
    assert R.proportionate_deduction_possible not in result.lines[0].reason_codes
    assert result.lines[1].reason_codes == [R.proportionate_deduction_possible]
    (note,) = result.bill_notes
    assert note.code is BillNoteCode.proportionate_deduction
    assert note.citation_ids == [prop.citation_id]


def test_sum_insured_exceeded_note() -> None:
    result = run([MEDS, MEDS], [MEDS_COVER], sum_insured=D(15000))
    assert notes(result) == {BillNoteCode.sum_insured_exceeded}
    assert run([MEDS], [MEDS_COVER], sum_insured=None).bill_notes == []
