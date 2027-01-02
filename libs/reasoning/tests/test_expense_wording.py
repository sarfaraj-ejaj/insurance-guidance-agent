"""Fixed expense sentences (Slice 10, X1b). Invented figures only."""

from decimal import Decimal

from guidance_domain import (
    BillNote,
    BillNoteCode,
    CategoryLimit,
    Citation,
    ExpenseAssessment,
    ExpenseReason,
    LineResult,
    Outcome,
    SourceType,
    TextSource,
)
from guidance_domain import ExpenseCategory as C
from guidance_reasoning import SCAN_NOTICE
from guidance_reasoning import expense_wording as w


def line(index: int = 0, **kw: object) -> LineResult:
    fields: dict[str, object] = {
        "index": index,
        "category": C.medicines,
        "amount": Decimal("1000"),
        "outcome": Outcome.cannot_determine,
    }
    return LineResult.model_validate(fields | kw)


def test_every_outcome_reason_and_note_has_a_sentence() -> None:
    assert set(w.OUTCOMES) == set(Outcome)
    assert set(w.REASONS) == set(ExpenseReason)
    assert set(w.NOTES) == set(BillNoteCode)


def test_templates_have_no_digits_links_or_payment_wording() -> None:
    for text in w.ALL_TEMPLATES:
        bare = text.split("{")[0]
        assert not any(ch.isdigit() for ch in bare), text
        assert "http" not in text
        for phrase in ("payable amount", "admissible", "eligible", "approved", "you will get"):
            assert phrase not in text.casefold(), text


def test_money_uses_indian_grouping() -> None:
    assert w.rupees(Decimal("9000")) == "₹9,000"
    assert w.rupees(Decimal("12345678.50")) == "₹1,23,45,678.50"
    assert w.rupees(Decimal("500.00")) == "₹500"


def test_line_with_limit_and_copay_gets_figure_sentences() -> None:
    result = line(
        category=C.room_rent,
        amount=Decimal("24000"),
        days=3,
        outcome=Outcome.appears_covered_with_limits,
        limit_amount=Decimal("15000"),
        above_limit=Decimal("9000"),
        copay_percent=Decimal("20"),
        copay_amount=Decimal("3000"),
    )
    out = w.render_expense(ExpenseAssessment(lines=[result]))
    text = " ".join(out.lines[0].texts)
    assert out.lines[0].texts[0] == w.OUTCOMES[Outcome.appears_covered_with_limits]
    assert "₹15,000" in text and "₹9,000" in text and "20%" in text and "₹3,000" in text
    assert out.disclaimer == w.DISCLAIMER
    assert out.notices == []
    assert w.render_expense(out) == out


def test_within_limit_states_no_zero_figure_and_reasons_are_explained() -> None:
    within = line(
        category=C.room_rent,
        amount=Decimal("4000"),
        days=1,
        outcome=Outcome.appears_covered_with_limits,
        limit_amount=Decimal("5000"),
        above_limit=Decimal("0"),
    )
    unknown = line(1, reason_codes=[ExpenseReason.no_clause])
    out = w.render_expense(ExpenseAssessment(lines=[within, unknown]))
    assert w.WITHIN_LIMIT in out.lines[0].texts
    assert "₹0" not in " ".join(out.lines[0].texts)
    assert out.lines[1].texts == [
        w.OUTCOMES[Outcome.cannot_determine],
        w.REASONS[ExpenseReason.no_clause],
    ]


def test_category_limit_is_shown_once() -> None:
    lines = [line(i, outcome=Outcome.appears_covered_with_limits) for i in range(2)]
    cap = CategoryLimit(
        category=C.medicines,
        total=Decimal("2000"),
        limit_amount=Decimal("1500"),
        above_limit=Decimal("500"),
    )
    out = w.render_expense(ExpenseAssessment(lines=lines, category_limits=[cap]))
    assert "₹500" in " ".join(out.lines[0].texts)
    assert "₹500" not in " ".join(out.lines[1].texts)


def test_scan_and_regulation_notes_are_added() -> None:
    citation = Citation(
        id="r1", source_type=SourceType.regulation, quote="Invented rule.", read_by=TextSource.ocr
    )
    out = w.render_expense(
        ExpenseAssessment(
            lines=[line(citation_ids=["r1"])],
            bill_notes=[BillNote(code=BillNoteCode.sum_insured_exceeded)],
            citations=[citation],
        )
    )
    assert w.REGULATION_NOTE in out.lines[0].texts
    assert out.bill_notes[0].text == w.NOTES[BillNoteCode.sum_insured_exceeded]
    assert out.notices == [SCAN_NOTICE]


def test_unaccounted_reason_does_not_promise_a_quote() -> None:
    # The passage may be withheld, so the sentence must not say one is shown.
    assert "quoted" not in w.REASONS[ExpenseReason.unaccounted_clause]
