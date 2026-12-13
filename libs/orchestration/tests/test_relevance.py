import pytest
from guidance_domain import Behaviour, LineOfBusiness, Passage, SourceType
from guidance_llm import FakeGateway, Task
from guidance_orchestration.relevance import passages_support_question, question_lines

from .conftest import compose_ok
from .test_chat import GENERAL, REWRITE, run


def p(text: str, lob: LineOfBusiness | None = None, title: str = "T") -> Passage:
    return Passage(
        id="a.1", source_id="a", title=title, text=text, line_of_business=lob,
        source_type=SourceType.public_info,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("question", "lines"),
    [
        ("What documents are usually needed when filing a motor claim?", {"motor"}),
        ("Is my car covered?", {"motor"}),
        ("What does a waiting period mean in a health insurance policy?", {"health"}),
        ("What is a deductible?", set()),
        ("How does a cashless claim work?", set()),
        ("What is a sum insured?", set()),
        ("What is co-payment?", set()),
        ("Is the careful reading of a policy needed?", set()),  # "car" inside a word
    ],
)
def test_question_lines(question: str, lines: set[str]) -> None:
    assert {x.value for x in question_lines(question)} == lines


def test_motor_question_unsupported_by_general_passages() -> None:
    q = "What documents are usually needed when filing a motor claim?"
    ps = [p("Keep bills and receipts.", LineOfBusiness.general)]
    assert not passages_support_question(q, ps)


def test_motor_question_supported_by_tag_or_text() -> None:
    q = "What documents are needed for a motor claim?"
    assert passages_support_question(q, [p("Keep the RC.", LineOfBusiness.motor)])
    assert passages_support_question(q, [p("For a vehicle claim keep the RC.")])


def test_health_question_supported_by_health_passage() -> None:
    q = "What does a waiting period mean in a health insurance policy?"
    assert passages_support_question(q, [p("Waiting period text.", LineOfBusiness.health)])


def test_question_without_line_is_not_judged() -> None:
    assert passages_support_question("What is a deductible?", [p("anything")])


async def test_chat_abstains_on_line_mismatch_without_compose(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway([GENERAL, REWRITE, compose_ok()])
    r = await run(
        gw, make_retriever, "What documents are usually needed when filing a motor claim?"
    )
    assert r.behaviour is Behaviour.abstain and r.answer is None
    assert Task.COMPOSE not in [c.task for c in gw.calls]


async def test_chat_still_answers_question_without_line(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway([GENERAL, REWRITE, compose_ok()])
    r = await run(gw, make_retriever, "What is a waiting period?")
    assert r.behaviour is Behaviour.answer


async def test_answerable_must_be_explicit_true(make_retriever) -> None:  # noqa: ANN001
    no_flag = compose_ok()
    del no_flag["answerable"]
    gw = FakeGateway([GENERAL, REWRITE, no_flag, no_flag])
    r = await run(gw, make_retriever)
    assert r.behaviour is Behaviour.abstain and r.answer is None


async def test_answerable_false_wins_over_claims(make_retriever) -> None:  # noqa: ANN001
    contradictory = compose_ok()
    contradictory["answerable"] = False
    gw = FakeGateway([GENERAL, REWRITE, contradictory])
    r = await run(gw, make_retriever)
    assert r.behaviour is Behaviour.abstain
    assert sum(c.task is Task.COMPOSE for c in gw.calls) == 1
