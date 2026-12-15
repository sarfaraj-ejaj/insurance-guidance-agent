"""Date parsing and waiting-period arithmetic. Pure; ``None`` whenever unsure."""

import calendar
import re
from datetime import date, timedelta

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}  # fmt: skip

_ISO = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})", re.ASCII)
_DMY_NUM = re.compile(r"(\d{1,2})([/\-.])(\d{1,2})\2(\d{4})", re.ASCII)
_DMY_NAME = re.compile(
    r"(\d{1,2})(?:st|nd|rd|th)?[\s\-.]*([A-Za-z]{3,9})\.?[\s\-,.]+(\d{4})", re.ASCII
)
_MDY_NAME = re.compile(r"([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?\s*,?\s+(\d{4})", re.ASCII)

_MAX_DAYS = 36_500
_MAX_MONTHS = 1_200


def _make(year: int, month: int, day: int) -> date | None:
    if not 1900 <= year <= 2200:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_date(text: str) -> date | None:
    """Parse common Indian date formats; numeric forms are day/month/year. ``None`` if unsure."""
    if not isinstance(text, str):
        return None
    s = text.strip()
    if not s or len(s) > 40:
        return None
    if m := _ISO.fullmatch(s):
        return _make(int(m[1]), int(m[2]), int(m[3]))
    if m := _DMY_NUM.fullmatch(s):
        return _make(int(m[4]), int(m[3]), int(m[1]))
    if m := _DMY_NAME.fullmatch(s):
        month = _MONTHS.get(m[2].lower())
        return _make(int(m[3]), month, int(m[1])) if month else None
    if m := _MDY_NAME.fullmatch(s):
        month = _MONTHS.get(m[1].lower())
        return _make(int(m[3]), month, int(m[2])) if month else None
    return None


def _valid_count(value: int | None, cap: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= cap


def waiting_period_end(
    start: date | None, *, days: int | None = None, months: int | None = None
) -> date | None:
    """Date the waiting period ends: start plus ``days``, or plus ``months`` clamped to month end.

    Exactly one of ``days``/``months`` must be given; anything else returns ``None``.
    """
    if not isinstance(start, date) or (days is None) == (months is None):
        return None
    try:
        if days is not None:
            if not _valid_count(days, _MAX_DAYS):
                return None
            return start + timedelta(days=days)
        if not _valid_count(months, _MAX_MONTHS):
            return None
        assert months is not None
        index = start.year * 12 + (start.month - 1) + months
        year, month = divmod(index, 12)
        month += 1
        day = min(start.day, calendar.monthrange(year, month)[1])
        return date(year, month, day)
    except (ValueError, OverflowError):
        return None


def waiting_period_served(
    start: date | None,
    as_of: date | None,
    *,
    days: int | None = None,
    months: int | None = None,
) -> bool | None:
    """True when ``as_of`` is on or after the end date; ``None`` if it cannot be computed."""
    if not isinstance(as_of, date):
        return None
    end = waiting_period_end(start, days=days, months=months)
    if end is None:
        return None
    return as_of >= end
