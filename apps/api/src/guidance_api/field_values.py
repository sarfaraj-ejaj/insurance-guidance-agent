"""Field states of a document and the checks on a value a user gives (Slice 6, D5 and D7).

Pure: no I/O, no logging. Values never appear in an error message. The store keeps a value as
given, so every check on it is made here.
"""

import re
import unicodedata
from datetime import datetime
from typing import Any

from guidance_core import ValidationError
from guidance_domain import CRITICAL_FIELDS, FieldAction, FieldState, TextSource
from guidance_reasoning import parse_date, parse_inr_amount
from pydantic import BaseModel, ConfigDict, Field

FIELD_NAMES = CRITICAL_FIELDS | {"product_name"}
MAX_VALUE_CHARS = 200
_POLICY_NUMBER = re.compile(r"[A-Za-z0-9 ./_#()-]{1,64}")
# Control, unassigned, private-use, surrogate, format and line or paragraph separators.
_REFUSED_CATEGORIES = frozenset(("Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp"))
_JOINERS = "‌‍"  # needed to spell some names in Indian scripts


class FieldRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: FieldAction
    value: str | None = None
    expected_version: int = Field(ge=0)  # 0 = nothing confirmed yet


class ConfirmationOut(BaseModel):
    action: FieldAction
    value: str | None
    version: int
    confirmed_at: datetime | None


class FieldOut(BaseModel):
    name: str
    value: str | None  # the machine reading, same as read_value (kept from Slice 2)
    page: int | None
    quote: str | None
    read_value: str | None
    read_by: TextSource
    confidence: float | None
    bbox: tuple[float, float, float, float] | None
    confirmation: ConfirmationOut | None
    version: int  # send as expected_version
    usable_value: str | None
    needs_confirmation: bool
    source_label: str


class VersionOut(BaseModel):
    version: int
    action: FieldAction
    value: str | None
    read_value: str | None
    created_at: datetime


class HistoryOut(BaseModel):
    name: str
    versions: list[VersionOut]


def _label(state: FieldState) -> str:
    """Says where the shown value came from. A user's value is never "the document says"."""
    read = state.read_value
    if state.action is FieldAction.confirmed:
        return f"You confirmed: {state.user_value}"
    if state.action is FieldAction.corrected:
        if read is None:
            return f"You entered: {state.user_value}"
        return f"You corrected this to: {state.user_value} (we read: {read})"
    if state.action is FieldAction.rejected:
        return "You told us this value is not yours."
    if read is None:
        return "We did not find a value for this."
    if state.read_by is TextSource.text_layer:
        return f"The document says: {read}"
    hint = "please confirm" if state.needs_confirmation else "not confirmed"
    return f"We read from your scan: {read} ({hint})"


def field_out(row: dict[str, Any]) -> FieldOut:
    """One ``get_field_states`` row."""
    action = FieldAction(row["action"]) if row.get("action") else None
    state = FieldState(
        name=row["name"],
        read_value=row["read_value"],
        read_by=TextSource(row["read_by"]),
        confidence=row.get("confidence"),
        action=action,
        user_value=row.get("user_value"),
        version=row.get("version", 0),
    )
    confirmation = None
    if action is not None:
        confirmation = ConfirmationOut(
            action=action,
            value=state.user_value,
            version=state.version,
            confirmed_at=row.get("confirmed_at"),
        )
    return FieldOut(
        name=state.name,
        value=state.read_value,
        page=row.get("page"),
        quote=row.get("quote"),
        read_value=state.read_value,
        read_by=state.read_by,
        confidence=state.confidence,
        bbox=row.get("bbox"),
        confirmation=confirmation,
        version=state.version,
        usable_value=state.usable_value,
        needs_confirmation=state.needs_confirmation,
        source_label=_label(state),
    )


def _invalid(message: str) -> ValidationError:
    return ValidationError(message, code="invalid_value")


def _shape_ok(name: str, value: str) -> bool:
    if name in ("policy_start_date", "policy_end_date"):
        return parse_date(value) is not None
    if name == "sum_insured":
        return parse_inr_amount(value) is not None
    if name == "policy_number":
        return bool(_POLICY_NUMBER.fullmatch(value)) and any(c.isdigit() for c in value)
    wanted = ("L",) if name == "insured_name" else ("L", "N")
    return any(unicodedata.category(c).startswith(wanted) for c in value)


def checked_value(
    name: str, action: FieldAction, value: str | None, read_value: str | None
) -> str | None:
    """The value to store, or a 422. ``confirmed`` must repeat the current reading."""
    if action is FieldAction.rejected:
        if value is not None:
            raise _invalid("Do not send a value when rejecting.")
        return None
    text = (value or "").strip()
    if any(unicodedata.category(c) in _REFUSED_CATEGORIES and c not in _JOINERS for c in text):
        raise _invalid("The value contains characters that are not allowed.")
    text = " ".join(text.split())
    if not text or len(text) > MAX_VALUE_CHARS:
        raise _invalid(f"A value of 1 to {MAX_VALUE_CHARS} characters is required.")
    if action is FieldAction.confirmed and (
        read_value is None or text != " ".join(read_value.split())
    ):
        raise _invalid("To confirm, send the value we read. To change it, use 'corrected'.")
    if not _shape_ok(name, text):
        raise _invalid("The value is not in a format that can be used for this field.")
    return text
