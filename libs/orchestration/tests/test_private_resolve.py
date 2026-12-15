from datetime import date

from guidance_domain import Outcome
from guidance_orchestration.private_resolve import (
    duration,
    is_relevant,
    question_date,
    repair_effect,
    resolve,
)
from guidance_reasoning import ClauseEffect, ClauseFinding

START = date(2030, 5, 28)


def f(effect: str, quote: str = "q") -> ClauseFinding:
    return ClauseFinding(passage_id="p", quote=quote, effect=ClauseEffect(effect))


def test_cap_is_limits_not_exclusion() -> None:
    cap = f("excludes", "costs above this limit are borne by the insured person.")
    assert repair_effect(cap).effect is ClauseEffect.limits
    copay = f("excludes", "A co-payment of 20% is payable by the insured person.")
    assert repair_effect(copay).effect is ClauseEffect.limits


def test_hard_exclusion_stays_exclusion() -> None:
    assert repair_effect(f("excludes", "Claims above 10 lakh are excluded.")).effect is (
        ClauseEffect.excludes
    )
    assert repair_effect(f("excludes", "Maternity expenses are not covered.")).effect is (
        ClauseEffect.excludes
    )


def test_relevance_is_topic_not_generic_words() -> None:
    assert not is_relevant(
        "Does the policy cover dental implants?", "Cosmetic procedures excluded."
    )
    assert is_relevant("Is new spectacles covered?", "Hearing aids and spectacles is excluded.")
    assert is_relevant("Is a hospital stay of two days covered?", "in-patient hospitalisation")
    assert is_relevant("Is it covered?", "anything")


def test_question_date() -> None:
    assert question_date("I had surgery on 26 August 2030. Is it covered?") == date(2030, 8, 26)
    assert question_date("surgery on 26/08/2030?") == date(2030, 8, 26)
    assert question_date("when I have not decided") is None
    assert question_date("between 1 May 2030 and 3 June 2030") is None  # two dates: never guess


def test_duration() -> None:
    assert duration([f("waiting_period", "within 180 days from the start")]) == (180, None)
    assert duration([f("waiting_period", "not until 2 years have passed")]) == (None, 24)
    assert duration([f("waiting_period", "30 days or 90 days")]) == (None, None)


def test_conflict_is_cannot_determine() -> None:
    r = resolve([f("covers"), f("excludes")], as_of=None, start=None)
    assert r.outcome is Outcome.cannot_determine and r.missing


def test_limits_only_is_covered_with_limits() -> None:
    r = resolve([f("limits")], as_of=None, start=None)
    assert r.outcome is Outcome.appears_covered_with_limits and r.assumptions


def test_covers_and_limits() -> None:
    assert resolve([f("covers"), f("limits")], as_of=None, start=None).outcome is (
        Outcome.appears_covered_with_limits
    )
    assert resolve([f("covers")], as_of=None, start=None).outcome is Outcome.appears_covered


def test_waiting_not_served_is_not_covered_from_code() -> None:
    w = f("waiting_period", "claims within 180 days from the Policy Start Date are not payable")
    r = resolve([w], as_of=date(2030, 8, 26), start=START)
    assert r.outcome is Outcome.appears_not_covered
    assert r.calc is not None and r.calc.end == date(2030, 11, 24) and not r.calc.served


def test_waiting_served_needs_a_covers_clause() -> None:
    w = f("waiting_period", "claims within 180 days from the Policy Start Date are not payable")
    served = date(2030, 12, 14)
    assert resolve([w, f("covers")], as_of=served, start=START).outcome is Outcome.appears_covered
    assert resolve([w], as_of=served, start=START).outcome is Outcome.cannot_determine


def test_waiting_without_date_or_start_cannot_be_decided() -> None:
    w = f("waiting_period", "within 180 days of the start")
    assert resolve([w, f("covers")], as_of=None, start=START).outcome is Outcome.cannot_determine
    assert resolve([w, f("covers")], as_of=START, start=None).outcome is Outcome.cannot_determine


def test_nothing_is_cannot_determine() -> None:
    assert resolve([], as_of=None, start=None).outcome is Outcome.cannot_determine
