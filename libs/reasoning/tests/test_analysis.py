import json
from copy import deepcopy

import pytest
from guidance_domain import Outcome, Passage, SourceType
from guidance_reasoning import (
    Analysis,
    ClauseEffect,
    ClauseFinding,
    analysis_json_schema,
    parse_analysis,
    verify_analysis,
)

E = ClauseEffect
O = Outcome  # noqa: E741


def passage(pid: str, text: str, st: SourceType = SourceType.user_policy) -> Passage:
    return Passage(id=pid, source_id="doc1", title="t", text=text, source_type=st)


def finding(
    effect: ClauseEffect, quote: str = "knee surgery is covered", pid: str = "p1"
) -> ClauseFinding:
    return ClauseFinding(passage_id=pid, quote=quote, effect=effect)


PASSAGES = [
    passage(
        "p1",
        "Section 4.  Knee surgery is covered\nup to the sum insured. Waiting period of 24 months.",
    ),
    passage("p2", "Cosmetic surgery is excluded."),
    passage("pub", "Knee surgery is covered everywhere.", SourceType.public_info),
    passage("reg", "Knee surgery is covered by regulation.", SourceType.regulation),
]


def test_schema_shape() -> None:
    schema = analysis_json_schema()
    json.dumps(schema)
    assert schema["properties"]["outcome"]["enum"] == [
        "appears_covered", "appears_covered_with_limits", "appears_not_covered", "cannot_determine",
    ]  # fmt: skip
    item = schema["properties"]["findings"]["items"]
    assert set(item["properties"]["effect"]["enum"]) == {e.value for e in E}
    assert set(schema["properties"]) == set(Analysis.model_fields)
    # read_by and quality are set by code from the passage; the model is never asked for them
    assert set(item["properties"]) == set(ClauseFinding.model_fields) - {"read_by", "quality"}


GOOD = {
    "outcome": "appears_covered",
    "findings": [{"passage_id": "p1", "page": 3, "quote": "q", "effect": "covers", "note": "n"}],
    "missing": ["m"],
    "assumptions": ["a"],
}


def test_parse_good_and_extra_keys() -> None:
    data = deepcopy(GOOD)
    data["extra"] = 1
    data["findings"][0]["confidence"] = 0.9
    a = parse_analysis(data)
    assert a is not None
    assert a.outcome is O.appears_covered
    assert a.findings[0].page == 3 and a.findings[0].effect is E.covers
    assert a.missing == ["m"] and a.assumptions == ["a"]


def test_parse_defaults() -> None:
    a = parse_analysis({"outcome": "cannot_determine"})
    assert a == Analysis()
    a = parse_analysis({"outcome": "cannot_determine", "findings": [], "missing": None})
    assert a == Analysis()
    f = {"passage_id": "p", "quote": "q", "effect": "other", "page": None}
    a = parse_analysis({"outcome": "cannot_determine", "findings": [f]})
    assert a is not None and a.findings[0].note == ""


def _mut(**kw: object) -> dict[str, object]:
    d = deepcopy(GOOD)
    d.update(kw)
    return d


@pytest.mark.parametrize(
    "data",
    [
        None, [], "x", 3, {}, {"outcome": "will_be_approved"}, {"outcome": None},
        {"outcome": 1}, _mut(outcome="APPEARS_COVERED"), _mut(findings="x"),
        _mut(findings=["x"]), _mut(findings=[{"passage_id": 1, "quote": "q", "effect": "covers"}]),
        _mut(findings=[{"passage_id": "p", "quote": "q", "effect": "approves"}]),
        _mut(findings=[{"passage_id": "p", "quote": "q"}]),
        _mut(findings=[{"passage_id": "p", "quote": None, "effect": "covers"}]),
        _mut(findings=[{"passage_id": "p", "quote": "q", "effect": "covers", "page": "3"}]),
        _mut(findings=[{"passage_id": "p", "quote": "q", "effect": "covers", "page": True}]),
        _mut(findings=[{"passage_id": "p", "quote": "q", "effect": "covers", "note": 5}]),
        _mut(missing="x"), _mut(missing=[1]), _mut(assumptions={"a": 1}),
    ],
)  # fmt: skip
def test_parse_rejects(data: object) -> None:
    assert parse_analysis(data) is None


def an(outcome: Outcome, *findings: ClauseFinding, **kw: list[str]) -> Analysis:
    return Analysis(outcome=outcome, findings=list(findings), **kw)


def test_verbatim_whitespace_case() -> None:
    f = finding(E.covers, "KNEE   surgery is\n covered")
    out = verify_analysis(an(O.appears_covered, f), PASSAGES)
    assert out.findings == [f]
    assert out.outcome is O.appears_covered


def test_drops_unverifiable_and_downgrades() -> None:
    bad = [
        finding(E.covers, "knee surgery is covered", pid="nope"),
        finding(E.covers, "hip surgery is covered"),
        finding(E.covers, "knee surgery is covered", pid="pub"),
        finding(E.covers, "knee surgery is covered", pid="reg"),
        finding(E.covers, "knee surgery is covered", pid="p2"),
        finding(E.covers, ""),
        finding(E.covers, "   "),
    ]
    out = verify_analysis(an(O.appears_covered, *bad), PASSAGES)
    assert out.findings == []
    assert out.outcome is O.cannot_determine
    assert len(out.missing) == 1 and "could not be verified" in out.missing[0]


def test_keeps_valid_drops_invalid_mixed() -> None:
    good = finding(E.covers)
    bad = finding(E.covers, "invented text")
    out = verify_analysis(an(O.appears_covered, bad, good), PASSAGES)
    assert out.findings == [good]
    assert out.outcome is O.appears_covered


def test_cannot_determine_stays_and_filters() -> None:
    out = verify_analysis(
        an(O.cannot_determine, finding(E.covers, "nope"), missing=["x"]), PASSAGES
    )
    assert out.outcome is O.cannot_determine and out.findings == [] and out.missing == ["x"]


def test_needs_matching_effect() -> None:
    out = verify_analysis(an(O.appears_covered, finding(E.other)), PASSAGES)
    assert out.outcome is O.cannot_determine and out.findings
    out = verify_analysis(an(O.appears_covered_with_limits, finding(E.limits)), PASSAGES)
    assert out.outcome is O.cannot_determine
    out = verify_analysis(an(O.appears_not_covered, finding(E.covers)), PASSAGES)
    assert out.outcome is O.cannot_determine
    out = verify_analysis(
        an(O.appears_not_covered, finding(E.excludes, "Cosmetic surgery", "p2")), PASSAGES
    )
    assert out.outcome is O.appears_not_covered


def test_conflict() -> None:
    f1 = finding(E.covers)
    f2 = finding(E.excludes, "Cosmetic surgery is excluded", "p2")
    for outcome in (O.appears_covered, O.appears_not_covered, O.appears_covered_with_limits):
        out = verify_analysis(an(outcome, f1, f2), PASSAGES)
        assert out.outcome is O.cannot_determine
        assert any("conflicting" in m for m in out.missing)
        assert out.findings == [f1, f2]


def test_limits_make_with_limits() -> None:
    for eff in (E.limits, E.waiting_period, E.condition):
        out = verify_analysis(
            an(O.appears_covered, finding(E.covers), finding(eff, "Waiting period")), PASSAGES
        )
        assert out.outcome is O.appears_covered_with_limits
    out = verify_analysis(an(O.appears_covered, finding(E.covers), finding(E.other)), PASSAGES)
    assert out.outcome is O.appears_covered


def test_never_upgrades() -> None:
    rank = {O.cannot_determine: 0, O.appears_not_covered: 1, O.appears_covered_with_limits: 1,
            O.appears_covered: 2}  # fmt: skip
    quotes = [("knee surgery is covered", "p1"), ("Waiting period", "p1"), ("zzz", "p1"),
              ("Cosmetic surgery is excluded", "p2")]  # fmt: skip
    effects = list(E)
    for outcome in O:
        for q1, p1 in quotes:
            for e1 in effects:
                for q2, p2 in quotes:
                    for e2 in effects:
                        a = an(outcome, finding(e1, q1, p1), finding(e2, q2, p2))
                        out = verify_analysis(a, PASSAGES)
                        if out.outcome is not outcome:
                            assert out.outcome is O.cannot_determine or (
                                outcome is O.appears_covered
                                and out.outcome is O.appears_covered_with_limits
                            )
                        assert rank[out.outcome] <= rank[outcome]
                        assert set(out.findings) <= set(a.findings)


def test_pure_and_deterministic() -> None:
    a = an(O.appears_covered, finding(E.covers), finding(E.covers, "bogus"), missing=["m"])
    snap = a.model_dump()
    pas = [p.model_copy() for p in PASSAGES]
    r1 = verify_analysis(a, PASSAGES)
    r2 = verify_analysis(a, PASSAGES)
    assert r1 == r2
    assert a.model_dump() == snap and pas == PASSAGES
    assert r1 is not a


def test_empty_inputs() -> None:
    assert verify_analysis(Analysis(), []).outcome is O.cannot_determine
    out = verify_analysis(an(O.appears_covered, finding(E.covers)), [])
    assert out.outcome is O.cannot_determine and out.findings == []


def test_adversarial_quotes() -> None:
    p = [passage("p1", "Covered: .* (a|b) [x] $ ^ \\d")]
    f = finding(E.covers, ".* (a|b) [x] $ ^ \\d", "p1")
    assert verify_analysis(an(O.appears_covered, f), p).findings == [f]
    out = verify_analysis(
        an(O.appears_covered, finding(E.covers, ".*", "p1")), [passage("p1", "abc")]
    )
    assert out.outcome is O.cannot_determine
    huge = "a" * 100_000
    out = verify_analysis(an(O.appears_covered, finding(E.covers, huge, "p1")), p)
    assert out.findings == []
