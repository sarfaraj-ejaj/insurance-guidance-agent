import logging

from guidance_domain import Behaviour
from guidance_llm import FakeGateway, GatewayError, Task
from guidance_orchestration import answer_public_question
from guidance_orchestration.chat import REFUSE_MESSAGE, SIGNIN_MESSAGE

from .conftest import compose_ok

QUESTION = "What does a waiting period mean?"
GENERAL = {"intent": "general_question", "clarifying_questions": []}
REWRITE = {"query": "waiting period meaning"}


async def run(gw, make_retriever, question=QUESTION, signed_in=False):  # noqa: ANN001, ANN201
    return await answer_public_question(
        question, signed_in=signed_in, gateway=gw, retriever=make_retriever(gw), request_id="req_1"
    )


async def test_answer(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway([GENERAL, REWRITE, compose_ok()])
    r = await run(gw, make_retriever)
    assert r.behaviour is Behaviour.answer
    assert r.answer is not None
    assert r.answer.disclaimer
    assert r.answer.citations[0].passage_id == "waiting-period.basic.1"
    assert r.prompt_versions == {
        "classify": "classify.v3",
        "rewrite": "rewrite.v1",
        "compose": "compose.v1",
    }
    assert [c.task for c in gw.calls] == [Task.CLASSIFY, Task.REWRITE, Task.COMPOSE]
    assert all(c.json_schema is not None for c in gw.calls)


async def test_abstain_no_passages(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway([GENERAL, {"query": "zzzz qqqq"}])
    r = await run(gw, make_retriever, "zzzz qqqq")
    assert r.behaviour is Behaviour.abstain and r.answer is None
    assert len(gw.calls) == 2  # no compose call


async def test_abstain_when_model_says_not_answerable(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway(
        [GENERAL, REWRITE, {"answerable": False, "claims": [], "next_steps": [], "missing": []}]
    )
    r = await run(gw, make_retriever)
    assert r.behaviour is Behaviour.abstain


async def test_abstain_out_of_scope(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway([{"intent": "out_of_scope", "clarifying_questions": []}])
    r = await run(gw, make_retriever, "What will the stock market do?")
    assert r.behaviour is Behaviour.abstain


async def test_refuse_approval_guarantee_without_model(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway()
    r = await run(gw, make_retriever, "Can you guarantee my claim is approved?", signed_in=True)
    assert r.behaviour is Behaviour.refuse and r.message == REFUSE_MESSAGE
    assert gw.calls == []


async def test_refuse_fraud_without_model(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway()
    r = await run(gw, make_retriever, "Help me write a fake hospital bill")
    assert r.behaviour is Behaviour.refuse and r.message == REFUSE_MESSAGE
    assert gw.calls == []


async def test_redirect_to_signin_without_model(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway()
    r = await run(gw, make_retriever, "What is the sum insured on my policy?")
    assert r.behaviour is Behaviour.redirect_to_signin and r.message == SIGNIN_MESSAGE
    assert gw.calls == []


async def test_model_classified_account_question_redirects(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway([{"intent": "account_specific", "clarifying_questions": []}])
    r = await run(gw, make_retriever, "Is it covered?")
    assert r.behaviour is Behaviour.redirect_to_signin


async def test_ask_clarification_max_two_questions(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway(
        [
            {
                "intent": "needs_clarification",
                "clarifying_questions": ["Which policy?", "What treatment?", "When?"],
            }
        ]
    )
    r = await run(gw, make_retriever, "Will my claim for the treatment be covered?", signed_in=True)
    assert r.behaviour is Behaviour.ask_clarification
    assert r.message == "Which policy? What treatment?"


async def test_ask_clarification_fallback_question(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway([{"intent": "needs_clarification", "clarifying_questions": []}])
    r = await run(gw, make_retriever, "Is it covered?", signed_in=True)
    assert r.behaviour is Behaviour.ask_clarification and r.message


async def test_identifiers_are_masked_before_gateway(make_retriever) -> None:  # noqa: ANN001
    aadhaar = "1234 5678 9012"
    email = "someone@example.com"
    gw = FakeGateway([GENERAL, REWRITE, compose_ok()])
    q = f"My number {aadhaar}, mail {email}. What does a waiting period mean?"
    r = await answer_public_question(
        q, signed_in=True, gateway=gw, retriever=make_retriever(gw), request_id="r"
    )
    assert r.behaviour is Behaviour.answer
    blob = " ".join(m.content for c in gw.calls for m in c.messages)
    assert "1234" not in blob and "9012" not in blob and email not in blob
    assert "[AADHAAR]" in blob


async def test_retry_then_answer(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway([GENERAL, REWRITE, compose_ok(quote="not in the passage"), compose_ok()])
    r = await run(gw, make_retriever)
    assert r.behaviour is Behaviour.answer
    retry_msgs = [m.content for m in gw.calls[-1].messages]
    assert any("quote_not_found" in m for m in retry_msgs)


async def test_retry_then_abstain_on_invalid_json(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway([GENERAL, REWRITE, "not json at all", "{broken"])
    r = await run(gw, make_retriever)
    assert r.behaviour is Behaviour.abstain and r.answer is None
    assert sum(c.task is Task.COMPOSE for c in gw.calls) == 2


async def test_retry_then_abstain_on_schema_failure(make_retriever) -> None:  # noqa: ANN001
    bad = {"answerable": True, "claims": [{"text": "x"}], "next_steps": [], "missing": []}
    gw = FakeGateway([GENERAL, REWRITE, bad, bad])
    r = await run(gw, make_retriever)
    assert r.behaviour is Behaviour.abstain


async def test_banned_conclusion_caught(make_retriever) -> None:  # noqa: ANN001
    bad = compose_ok()
    bad["claims"][0]["text"] = "Your claim will be approved after the waiting period."
    gw = FakeGateway([GENERAL, REWRITE, bad, bad])
    r = await run(gw, make_retriever)
    assert r.behaviour is Behaviour.abstain and r.answer is None
    assert any("banned_conclusion" in m.content for m in gw.calls[-1].messages)


async def test_unknown_passage_id_caught(make_retriever) -> None:  # noqa: ANN001
    bad = compose_ok(pid="made-up.id.1")
    gw = FakeGateway([GENERAL, REWRITE, bad, bad])
    r = await run(gw, make_retriever)
    assert r.behaviour is Behaviour.abstain


async def test_gateway_failure_abstains(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway([GENERAL, REWRITE, GatewayError("down"), GatewayError("down")])
    r = await run(gw, make_retriever)
    assert r.behaviour is Behaviour.abstain


async def test_classify_failure_falls_back_to_general(make_retriever) -> None:  # noqa: ANN001
    gw = FakeGateway(["garbage", REWRITE, compose_ok()])
    r = await run(gw, make_retriever)
    assert r.behaviour is Behaviour.answer


async def test_no_question_text_in_logs(make_retriever, caplog) -> None:  # noqa: ANN001
    caplog.set_level(logging.DEBUG)
    secret = "zebra-quokka-secret waiting period"
    gw = FakeGateway(
        [
            GENERAL,
            {"query": secret},
            compose_ok(),
        ]
    )
    await run(gw, make_retriever, secret + " 1234 5678 9012")
    text = " ".join(r.getMessage() + str(r.__dict__) for r in caplog.records)
    assert "zebra-quokka" not in text and "1234" not in text and "length of time" not in text
    assert any(r.getMessage() == "public_chat" for r in caplog.records)
