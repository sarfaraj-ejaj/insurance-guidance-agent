"""Slice 9 as-of selection and version-change wording. All documents here are invented."""

from datetime import date

import pytest
from guidance_domain import TemporalBasis
from guidance_reasoning import as_of_for, question_as_of, version_change_note

TODAY = date(2026, 12, 26)
EVENT = date(2025, 3, 3)
ADMIT = date(2025, 3, 1)


@pytest.mark.parametrize(
    ("basis", "event", "admission", "expected"),
    [
        (TemporalBasis.event_date, EVENT, ADMIT, EVENT),
        (TemporalBasis.event_date, EVENT, None, EVENT),
        (TemporalBasis.event_date, None, ADMIT, ADMIT),
        (TemporalBasis.event_date, None, None, None),
        (TemporalBasis.current, EVENT, ADMIT, TODAY),
        (TemporalBasis.current, None, None, TODAY),
    ],
)
def test_as_of_for(
    basis: TemporalBasis, event: date | None, admission: date | None, expected: date | None
) -> None:
    assert as_of_for(basis, event, admission, TODAY) == expected


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("How do I raise a grievance?", TODAY),
        ("What applied on 3 March 2025?", date(2025, 3, 3)),
        ("What applied on 3rd of March, 2025?", date(2025, 3, 3)),
        ("What applied on March 3, 2025?", date(2025, 3, 3)),
        ("admitted 03/03/2025, what is the rule", date(2025, 3, 3)),
        ("admitted 2025-03-03. discharged?", date(2025, 3, 3)),
        ("On 3 March 2025 (03-03-2025) what applied?", date(2025, 3, 3)),
        ("What applied in March 2025?", TODAY),  # not a full date
        ("My surgery is on 5 January 2027, what applies?", TODAY),  # not past
        ("Is it 30 days for a claim of 5 lakh 2000?", TODAY),
        ("Admitted 3 March 2025, rejected 9 June 2025. What applies?", None),
        ("What applied on 31/02/2025?", None),
        ("What applied on 31 February 2025?", None),
    ],
)
def test_question_as_of(question: str, expected: date | None) -> None:
    assert question_as_of(question, TODAY) == expected


START, END = date(2024, 4, 1), date(2025, 6, 1)


def test_change_note_wording() -> None:
    assert version_change_note(EVENT, START, END, TODAY) == (
        "This is the version in force on 3 March 2025. It has changed since."
    )


@pytest.mark.parametrize(
    ("as_of", "start", "end"),
    [
        (EVENT, START, None),  # still open
        (EVENT, START, date(2027, 4, 1)),  # closes later: not changed yet
        (END, START, END),  # end is exclusive: not in force, so nothing to say
        (date(2024, 3, 31), START, END),
        (EVENT, None, END),  # start unknown
        (TODAY, START, TODAY),
    ],
)
def test_change_note_silent(as_of: date, start: date | None, end: date | None) -> None:
    assert version_change_note(as_of, start, end, TODAY) is None


def test_change_note_boundaries() -> None:
    assert version_change_note(START, START, END, TODAY) is not None
    assert version_change_note(EVENT, START, TODAY, TODAY) is not None  # replaced as of today
