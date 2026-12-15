from datetime import date

import pytest
from guidance_reasoning import parse_date, waiting_period_end, waiting_period_served


@pytest.mark.parametrize(
    "text",
    ["1 April 2031", "01/04/2031", "1-Apr-2031", "April 1, 2031", "2031-04-01", " 1st April 2031 ",
     "1 apr 2031", "Apr 1 2031", "1.4.2031", "1-4-2031"],
)  # fmt: skip
def test_formats(text: str) -> None:
    assert parse_date(text) == date(2031, 4, 1)


def test_day_first() -> None:
    assert parse_date("04/05/2031") == date(2031, 5, 4)


@pytest.mark.parametrize(
    "text",
    ["", "   ", "31 February 2031", "31/02/2031", "29/02/2031", "04/05/06", "1 April 31",
     "1 Foo 2031", "13/13/2031", "0/1/2031", "2031-13-01", "tomorrow", "1 April 2031 extra",
     "٠١/٠٤/٢٠٣١", "1/4/203", "1/4/20311", "x" * 500, "1 April 1500", "1/4/2031/5"],
)  # fmt: skip
def test_rejects(text: str) -> None:
    assert parse_date(text) is None


def test_leap_day() -> None:
    assert parse_date("29/02/2032") == date(2032, 2, 29)
    assert parse_date("29 Feb 2100") is None


def test_non_string() -> None:
    assert parse_date(None) is None  # type: ignore[arg-type]


def test_end_days_and_months() -> None:
    assert waiting_period_end(date(2031, 1, 1), days=30) == date(2031, 1, 31)
    assert waiting_period_end(date(2031, 4, 1), months=24) == date(2033, 4, 1)
    assert waiting_period_end(date(2031, 1, 31), months=1) == date(2031, 2, 28)
    assert waiting_period_end(date(2032, 1, 31), months=1) == date(2032, 2, 29)
    assert waiting_period_end(date(2031, 11, 30), months=3) == date(2032, 2, 29)
    assert waiting_period_end(date(2031, 12, 31), months=2) == date(2032, 2, 29)
    assert waiting_period_end(date(2032, 2, 29), months=12) == date(2033, 2, 28)
    assert waiting_period_end(date(2031, 5, 5), days=0) == date(2031, 5, 5)


def test_end_bad_input() -> None:
    d = date(2031, 1, 1)
    assert waiting_period_end(None, days=1) is None
    assert waiting_period_end(d) is None
    assert waiting_period_end(d, days=1, months=1) is None
    assert waiting_period_end(d, days=-1) is None
    assert waiting_period_end(d, months=-1) is None
    assert waiting_period_end(d, days=True) is None
    assert waiting_period_end(d, days=10**9) is None
    assert waiting_period_end(date(9999, 12, 31), days=5) is None
    assert waiting_period_end(date(9999, 12, 31), months=5) is None


def test_months_property_matches_clamp() -> None:
    for year in (2031, 2032, 2100):
        for month in range(1, 13):
            for day in (1, 15, 28, 29, 30, 31):
                try:
                    start = date(year, month, day)
                except ValueError:
                    continue
                for n in range(0, 40):
                    end = waiting_period_end(start, months=n)
                    assert end is not None
                    assert (end.year * 12 + end.month) - (start.year * 12 + start.month) == n
                    assert end.day <= start.day
                    assert end >= start


def test_served() -> None:
    s = date(2031, 1, 1)
    assert waiting_period_served(s, date(2031, 1, 30), days=30) is False
    assert waiting_period_served(s, date(2031, 1, 31), days=30) is True
    assert waiting_period_served(s, date(2033, 1, 1), months=24) is True
    assert waiting_period_served(s, date(2032, 12, 31), months=24) is False
    assert waiting_period_served(s, date(2020, 1, 1), days=30) is False
    assert waiting_period_served(None, s, days=1) is None
    assert waiting_period_served(s, None, days=1) is None
    assert waiting_period_served(s, s) is None
