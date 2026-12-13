from datetime import UTC, datetime

import pytest
from guidance_domain import (
    Answer,
    AnswerClaim,
    Basis,
    Citation,
    Outcome,
    Passage,
    SourceType,
    Support,
)
from guidance_safety import VIOLATION_CODES, check_answer

TEXT = "A deductible is the amount you pay\n  before the insurer pays. It is  fixed per policy."


def passage(pid: str = "p1", st: SourceType = SourceType.public_info) -> Passage:
    return Passage(id=pid, source_id="s", title="T", text=TEXT, source_type=st)


def cite(
    cid: str = "c1",
    pid: str | None = "p1",
    quote: str = "amount you pay before",
    st: SourceType = SourceType.public_info,
) -> Citation:
    return Citation(id=cid, source_type=st, quote=quote, passage_id=pid)


def answer(claims: list[AnswerClaim], citations: list[Citation]) -> Answer:
    return Answer.model_construct(
        answer_id="a",
        question_id="q",
        outcome=Outcome.appears_covered,
        support=Support.partly_supported,
        claims=claims,
        citations=citations,
        missing=[],
        assumptions=[],
        next_steps=[],
        disclaimer="d",
        generated_at=datetime.now(UTC),
    )


def claim(
    text: str = "It is a fixed amount.",
    basis: Basis = Basis.general_information,
    ids: list[str] | None = None,
) -> AnswerClaim:
    return AnswerClaim(text=text, basis=basis, citation_ids=ids if ids is not None else ["c1"])


def codes(a: Answer, ps: list[Passage] | None = None) -> list[str]:
    return [v.code for v in check_answer(a, ps if ps is not None else [passage()])]


def test_clean_answer() -> None:
    assert codes(answer([claim()], [cite()])) == []


@pytest.mark.parametrize("quote", ["AMOUNT  YOU PAY BEFORE", "fixed per\npolicy", "Is   fixed"])
def test_quote_normalised(quote: str) -> None:
    assert codes(answer([claim()], [cite(quote=quote)])) == []


@pytest.mark.parametrize("quote", ["amount you owe", ""])
def test_quote_missing(quote: str) -> None:
    assert codes(answer([claim()], [cite(quote=quote)])) == ["quote_not_found"]


def test_unknown_passage() -> None:
    assert codes(answer([claim()], [cite(pid="zzz")])) == ["unknown_citation"]
    assert codes(answer([claim()], [cite(pid=None)])) == ["unknown_citation"]


def test_unknown_claim_citation() -> None:
    assert codes(answer([claim(ids=["nope"])], [cite()])) == ["unknown_claim_citation"]


def test_source_type_mismatch() -> None:
    a = answer([claim()], [cite(st=SourceType.regulation)])
    assert codes(a) == ["source_type_mismatch"]


@pytest.mark.parametrize(
    "text",
    [
        "Your claim will be approved.",
        "Your claim WILL  BE  APPROVED.",
        "This is guaranteed.",
        "You are entitled to a refund.",
        "You're entitled to this.",
        "It will definitely work.",
    ],
)
def test_banned(text: str) -> None:
    assert codes(answer([claim(text)], [cite()])) == ["banned_conclusion"]


@pytest.mark.parametrize(
    "text",
    [
        "Approval is not guaranteed.",
        "The claim will not be approved automatically.",
        "Insurers may approve claims.",
    ],
)
def test_banned_not_false_positive(text: str) -> None:
    assert codes(answer([claim(text)], [cite()])) == []


def test_basis_needs_source() -> None:
    a = answer([claim(basis=Basis.regulation_says)], [cite()])
    assert codes(a) == ["basis_source_missing"]
    a = answer([claim(basis=Basis.policy_says, ids=[])], [cite()])
    assert codes(a) == ["basis_source_missing"]


def test_basis_satisfied() -> None:
    ps = [passage(st=SourceType.regulation)]
    a = answer([claim(basis=Basis.regulation_says)], [cite(st=SourceType.regulation)])
    assert codes(a, ps) == []


def test_codes_are_listed() -> None:
    assert {"unknown_citation", "quote_not_found", "banned_conclusion"} <= set(VIOLATION_CODES)
