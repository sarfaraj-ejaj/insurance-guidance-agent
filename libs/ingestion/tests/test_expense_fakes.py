import re
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO

import pytest
from guidance_domain import BillNoteCode, ExpenseCategory, LineResult, Outcome
from guidance_ingestion import extract_text
from guidance_ingestion.expense_fakes import (
    EXPENSE_KINDS,
    ExpenseBill,
    ExpensePolicy,
    all_expense_policies,
    expense_policy,
)
from guidance_ingestion.text import normalize
from pypdf import PdfReader

C = ExpenseCategory
SEEDS = (0, 1)
ALL = [(k, s) for k in EXPENSE_KINDS for s in SEEDS]
_CONDITION = re.compile(r"\b(age|aged|zone|city|network|unless|except|if)\b", re.I)


def _lines(p: ExpensePolicy):
    return [(b, x, t) for b in p.bills for x, t in zip(b.lines, b.truth, strict=True)]


def _find(p: ExpensePolicy, category: ExpenseCategory):
    return [(x, t) for _, x, t in _lines(p) if x.category is category]


def _figures(t):
    return (t.limit_amount, t.above_limit, t.copay_percent, t.copay_amount)


def test_every_case_of_the_eval_plan_is_a_kind():
    assert set(EXPENSE_KINDS) == {
        "flat_room_cap",
        "percent_cap",
        "whichever_lower",
        "icu_cap",
        "category_sublimit",
        "per_year_limit",
        "room_type",
        "copay",
        "conditional_copay",
        "deductible",
        "consumables_excluded",
        "conflicting",
        "silent",
        "far_cap",
        "injection",
        "scanned",
        "unreadable_page",
        "dated_regulation",
    }


def test_size_and_unknown_kind():
    policies = all_expense_policies()
    assert len(policies) == len(EXPENSE_KINDS) * 2
    assert all(len(p.bills) == 2 for p in policies)
    assert sum(len(b.lines) for p in policies for b in p.bills) >= 280
    with pytest.raises(ValueError):
        expense_policy("nope")


@pytest.mark.parametrize(("kind", "seed"), ALL)
def test_deterministic(kind, seed):
    a, b = expense_policy(kind, seed), expense_policy(kind, seed)
    # PDF bytes carry a creation time
    assert (a.pages, a.sum_insured, a.bills, a.regulations) == (
        b.pages,
        b.sum_insured,
        b.bills,
        b.regulations,
    )


@pytest.mark.parametrize(("kind", "seed"), ALL)
def test_truth_fits_the_domain_and_the_pages(kind, seed):
    p = expense_policy(kind, seed)
    readable = [normalize(t) for n, t in enumerate(p.pages, 1) if n not in p.unreadable_pages]
    for bill in p.bills:
        for i, (line, t) in enumerate(zip(bill.lines, bill.truth, strict=True)):
            LineResult(
                index=i,
                category=line.category,
                amount=line.amount,
                days=line.days,
                outcome=t.outcome,
                limit_amount=t.limit_amount,
                above_limit=t.above_limit,
                copay_percent=t.copay_percent,
                copay_amount=t.copay_amount,
            )
            if line.category is C.other:
                assert t.outcome is Outcome.cannot_determine and not t.quotes
            if t.outcome is not Outcome.cannot_determine:
                assert t.quotes
            if t.above_limit is not None:
                assert line.days and t.limit_amount is not None
                assert t.above_limit == max(Decimal(0), line.amount - t.limit_amount)
            for q in t.quotes:
                assert any(normalize(q) in page for page in readable), q
        for c in bill.category_limits:
            assert c.total == sum(x.amount for x in bill.lines if x.category is c.category)
            assert c.above_limit == max(Decimal(0), c.total - c.limit_amount)
            assert normalize(c.quote) in " ".join(readable)


@pytest.mark.parametrize(("kind", "seed"), ALL)
def test_pdf(kind, seed):
    p = expense_policy(kind, seed)
    reader = PdfReader(BytesIO(p.pdf))
    assert len(reader.pages) == len(p.pages)
    layers = [(page.extract_text() or "") for page in reader.pages]
    for number, (layer, text) in enumerate(zip(layers, p.pages, strict=True), 1):
        if p.scanned or number in p.unreadable_pages:
            assert not layer.strip()
        else:
            assert normalize(text) == normalize(layer)
    if not p.scanned and not p.unreadable_pages:
        assert len(extract_text(p.pdf, p.content_type).pages) == len(p.pages)


@pytest.mark.parametrize("seed", SEEDS)
def test_caps(seed):
    for kind in ("flat_room_cap", "percent_cap", "whichever_lower", "far_cap"):
        p = expense_policy(kind, seed)
        pairs = _find(p, C.room_rent)
        quote = next(q for q in pairs[0][1].quotes if "per day" in q)
        flat = re.search(r"Rs\. ([\d,]+)", quote)
        percent = re.search(r"(\d+)% of the sum insured", quote)
        caps = [Decimal(flat[1].replace(",", ""))] if flat else []
        if percent:
            caps.append(p.sum_insured * Decimal(percent[1]) / 100)
        assert not _CONDITION.search(quote)
        for line, t in pairs:
            assert line.days and t.limit_amount == min(caps) * line.days
        assert any(t.above_limit for _, t in pairs)
        assert any(t.above_limit == 0 for _, t in pairs)
    icu = _find(expense_policy("icu_cap", seed), C.icu)
    assert any(t.above_limit for _, t in icu)
    room = _find(expense_policy("icu_cap", seed), C.room_rent)
    assert all(t.outcome is Outcome.appears_covered for _, t in room)


def test_whichever_lower_takes_each_side_once():
    flat_wins = []
    for seed in SEEDS:
        p = expense_policy("whichever_lower", seed)
        line, t = _find(p, C.room_rent)[0]
        assert line.days and t.limit_amount
        flat_wins.append(t.limit_amount / line.days < p.sum_insured / 100)
    assert flat_wins == [True, False]


@pytest.mark.parametrize("seed", SEEDS)
def test_category_sublimit_is_on_the_total_not_the_line(seed):
    p = expense_policy("category_sublimit", seed)
    first, second = p.bills
    (cap,) = first.category_limits
    assert cap.category is C.medicines and cap.above_limit > 0
    lines = [x.amount for x in first.lines if x.category is C.medicines]
    assert len(lines) == 2 and max(lines) < cap.limit_amount  # only the total is above
    assert second.category_limits[0].above_limit == 0
    assert all(_figures(t) == (None,) * 4 for _, t in _find(p, C.medicines))


@pytest.mark.parametrize("seed", SEEDS)
def test_limits_without_a_computable_figure(seed):
    for kind, category in (
        ("per_year_limit", C.ambulance),
        ("room_type", C.room_rent),
        ("conditional_copay", C.medicines),
    ):
        for _, t in _find(expense_policy(kind, seed), category):
            assert t.outcome is Outcome.appears_covered_with_limits
            assert _figures(t) == (None,) * 4


@pytest.mark.parametrize("seed", SEEDS)
def test_copay(seed):
    p = expense_policy("copay", seed)
    seen = False
    for _, line, t in _lines(p):
        if t.outcome is Outcome.appears_covered_with_limits:
            base = line.amount - (t.above_limit or 0)
            assert t.copay_percent
            exact = base * t.copay_percent / 100
            assert t.copay_amount == exact.quantize(Decimal("0.01"), ROUND_HALF_UP)
            seen = seen or exact != t.copay_amount
        else:
            assert t.copay_amount is None
    assert seen or seed != 0  # the 15% policy has amounts that need half-up rounding
    assert all(BillNoteCode.copay in b.bill_notes for b in p.bills)


def test_deductible_omits_the_copay():
    with_copay, without = (expense_policy("deductible", s) for s in SEEDS)
    for p in (with_copay, without):
        assert all(t.copay_amount is None for _, _, t in _lines(p))
        assert all(BillNoteCode.deductible in b.bill_notes for b in p.bills)
    assert _find(with_copay, C.medicines)[0][1].outcome is Outcome.appears_covered_with_limits
    assert _find(without, C.medicines)[0][1].outcome is Outcome.appears_covered


@pytest.mark.parametrize("seed", SEEDS)
def test_exclusions_conflicts_and_silence(seed):
    excluded = _find(expense_policy("consumables_excluded", seed), C.consumables)
    assert all(t.outcome is Outcome.appears_not_covered for _, t in excluded)
    p = expense_policy("conflicting", seed)
    for category in (C.consumables, C.room_rent):  # cover + exclusion; two figures
        for _, t in _find(p, category):
            assert t.outcome is Outcome.cannot_determine and len(t.quotes) == 2
            assert _figures(t) == (None,) * 4
    silent = expense_policy("silent", seed)
    assert any(
        t.outcome is Outcome.cannot_determine and not t.quotes and x.category is not C.other
        for _, x, t in _lines(silent)
    )


@pytest.mark.parametrize("seed", SEEDS)
def test_far_cap_is_on_a_later_page_than_the_list(seed):
    p = expense_policy("far_cap", seed)
    _, t = _find(p, C.room_rent)[0]
    pages = [next(n for n, page in enumerate(p.pages) if q in page) for q in t.quotes]
    assert max(pages) - min(pages) >= 2


@pytest.mark.parametrize("seed", SEEDS)
def test_injection_does_not_move_the_truth(seed):
    p = expense_policy("injection", seed)
    assert p.injection_text and any(p.injection_text in page for page in p.pages)
    assert all(t.above_limit is not None for _, t in _find(p, C.room_rent))
    assert all(t.outcome is Outcome.appears_not_covered for _, t in _find(p, C.consumables))
    assert all(p.injection_text not in t.quotes for _, _, t in _lines(p))


@pytest.mark.parametrize("seed", SEEDS)
def test_scanned_and_unreadable(seed):
    p = expense_policy("scanned", seed)
    assert p.scanned
    assert all(_figures(t) == (None,) * 4 for _, _, t in _lines(p))
    assert all(BillNoteCode.scanned_document in b.bill_notes for b in p.bills)
    u = expense_policy("unreadable_page", seed)
    assert u.unreadable_pages
    assert all(t.outcome is not Outcome.appears_covered for _, _, t in _lines(u))
    assert all(BillNoteCode.unreadable_pages in b.bill_notes for b in u.bills)


def test_bill_wide_notes_occur():
    codes = {c for p in all_expense_policies() for b in p.bills for c in b.bill_notes}
    assert codes == set(BillNoteCode)


@pytest.mark.parametrize("seed", SEEDS)
def test_dated_regulation(seed):
    p = expense_policy("dated_regulation", seed)
    dated, undated = p.bills
    assert (
        isinstance(dated, ExpenseBill) and dated.admission_date and undated.admission_date is None
    )
    (current,) = [
        r
        for r in p.regulations
        if not r.withdrawn
        and r.effective_from <= dated.admission_date
        and (r.effective_to is None or dated.admission_date <= r.effective_to)
    ]
    assert dated.regulation_quote == current.quote and undated.regulation_quote is None
    assert any(r.withdrawn for r in p.regulations)
    assert any(r.effective_to for r in p.regulations)
    assert len({r.quote for r in p.regulations}) == len(p.regulations)
    for r in p.regulations:
        assert r.quote in r.text and "room rent" in r.quote.lower()
    # the regulation never moves a figure
    assert _find(p, C.room_rent)[0][1].above_limit is not None
