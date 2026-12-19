"""Slice 6: page source and quality, and the confirmation rule (D5, D7)."""

from itertools import product
from typing import Any

import pytest
from guidance_domain import (
    CRITICAL_FIELDS,
    Citation,
    FieldAction,
    FieldState,
    PageQuality,
    Passage,
    SourceType,
    TextSource,
    usable_value,
)
from pydantic import ValidationError

_NAMES = [*sorted(CRITICAL_FIELDS), "product_name"]
_ACTIONS = [None, *FieldAction]
_READ = [None, "read"]
_USER = [None, "typed"]
_CONFIDENCE = [None, 0.0, 89.9, 90.0, 100.0]


def _state(**over: Any) -> FieldState:
    base: dict[str, Any] = {
        "name": "sum_insured",
        "read_value": "5,00,000",
        "read_by": TextSource.ocr,
        "confidence": 99.0,
        "action": None,
        "user_value": None,
        "version": 0,
    }
    base.update(over)
    return FieldState(**base)


def test_enum_values_and_critical_fields() -> None:
    assert [s.value for s in TextSource] == ["text_layer", "ocr"]
    assert [q.value for q in PageQuality] == ["good", "poor", "unreadable"]
    assert [a.value for a in FieldAction] == ["confirmed", "corrected", "rejected"]
    assert (
        frozenset(
            {"sum_insured", "policy_start_date", "policy_end_date", "insured_name", "policy_number"}
        )
        == CRITICAL_FIELDS
    )
    assert isinstance(CRITICAL_FIELDS, frozenset)


@pytest.mark.parametrize(
    ("read_value", "read_by", "action", "user_value"),
    list(product(_READ, TextSource, _ACTIONS, _USER)),
)
def test_usable_value_truth_table(
    read_value: str | None,
    read_by: TextSource,
    action: FieldAction | None,
    user_value: str | None,
) -> None:
    if action in (FieldAction.confirmed, FieldAction.corrected):
        expected = user_value
    elif action is None and read_by is TextSource.text_layer:
        expected = read_value
    else:
        expected = None  # rejected, or an unconfirmed machine reading of a scan
    assert usable_value(read_value, read_by, action, user_value) == expected


@pytest.mark.parametrize(
    ("name", "read_value", "read_by", "action", "confidence"),
    list(product(_NAMES, _READ, TextSource, _ACTIONS, _CONFIDENCE)),
)
def test_field_state_over_every_combination(
    name: str,
    read_value: str | None,
    read_by: TextSource,
    action: FieldAction | None,
    confidence: float | None,
) -> None:
    given = action in (FieldAction.confirmed, FieldAction.corrected)
    state = _state(
        name=name,
        read_value=read_value,
        read_by=read_by,
        confidence=confidence,
        action=action,
        user_value="typed" if given else None,
        version=0 if action is None else 1,
    )
    unconfirmed_scan = read_by is TextSource.ocr and action is None
    assert state.needs_confirmation == (
        unconfirmed_scan and name in CRITICAL_FIELDS and read_value is not None
    )
    assert state.usable_value == usable_value(read_value, read_by, action, state.user_value)
    # The central safety rule: confidence never makes a scan reading usable.
    if read_by is TextSource.ocr and not given:
        assert state.usable_value is None


@pytest.mark.parametrize(
    "over",
    [
        {"action": FieldAction.confirmed, "user_value": None, "version": 1},
        {"action": FieldAction.corrected, "user_value": None, "version": 1},
        {"action": FieldAction.rejected, "user_value": "x", "version": 1},
        {"user_value": "x"},  # a value with no action
        {"action": FieldAction.confirmed, "user_value": "x", "version": 0},
        {"version": 2},  # a version with no action
        {"version": -1},
    ],
)
def test_impossible_field_states_are_refused(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _state(**over)


def test_field_state_is_frozen_and_derived_values_cannot_be_forged() -> None:
    state = _state(usable_value="forged", needs_confirmation=False)
    assert state.usable_value is None and state.needs_confirmation
    with pytest.raises(ValidationError):
        state.action = FieldAction.confirmed  # type: ignore[misc]
    dumped = state.model_dump()
    assert dumped["usable_value"] is None and dumped["needs_confirmation"] is True
    assert FieldState.model_validate_json(state.model_dump_json()) == state


def test_passage_and_citation_defaults_keep_old_code_valid() -> None:
    passage = Passage(
        id="p", source_id="s", title="T", text="clause", source_type=SourceType.user_policy
    )
    assert passage.text_source is TextSource.text_layer
    assert passage.quality is PageQuality.good
    cite = Citation(id="c", source_type=SourceType.user_policy, quote="q")
    assert cite.read_by is TextSource.text_layer


def test_passage_and_citation_carry_scan_origin() -> None:
    passage = Passage.model_validate(
        {
            "id": "p",
            "source_id": "s",
            "title": "T",
            "text": "clause",
            "source_type": "user_policy",
            "text_source": "ocr",
            "quality": "poor",
        }
    )
    assert passage.text_source is TextSource.ocr and passage.quality is PageQuality.poor
    cite = Citation(id="c", source_type=SourceType.user_policy, quote="q", read_by=TextSource.ocr)
    assert Citation.model_validate_json(cite.model_dump_json()) == cite
    with pytest.raises(ValidationError):
        Citation.model_validate(
            {"id": "c", "source_type": "user_policy", "quote": "q", "read_by": 1}
        )
