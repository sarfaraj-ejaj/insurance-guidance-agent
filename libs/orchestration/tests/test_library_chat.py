"""Public chat over the fake library: dated versions, labels, abstention."""

from datetime import date
from typing import Any

from guidance_domain import Basis, Behaviour, SourceType
from guidance_llm import FakeGateway
from guidance_orchestration import answer_public_question
from guidance_reasoning import NO_VERSION_FOR_DATE, UNCLEAR_QUESTION_DATE
from guidance_retrieval import InMemoryIndex, Retriever

from .library_support import TODAY, FakeLibrary, law

NEW = "The insurer is to reply to a claim within fifteen days."
OLD = "The insurer is to reply to a claim within thirty days."
INTENT = {"intent": "general_question", "clarifying_questions": []}
REWRITE = {"query": "insurer reply to claim"}


def library() -> FakeLibrary:
    return FakeLibrary(
        [
            law("new", NEW),
            law("old", OLD, version="v1", start=date(2043, 1, 1), end=date(2044, 1, 1)),
        ]
    )


def compose(pid: str, quote: str, text: str = "The circular says an insurer is to reply.") -> dict:
    return {
        "answerable": True,
        "claims": [{"text": text, "passage_id": pid, "quote": quote}],
        "next_steps": [],
        "missing": [],
    }


async def ask(question: str, *replies: Any, lib: FakeLibrary | None = None):  # noqa: ANN201
    gw = FakeGateway([INTENT, REWRITE, *replies])
    result = await answer_public_question(
        question,
        signed_in=False,
        gateway=gw,
        retriever=Retriever(InMemoryIndex(), gw, regulation=lib or library()),
        request_id="req_1",
        today=TODAY,
    )
    return result, gw


async def test_today_answer_is_a_dated_regulation_citation() -> None:
    r, _ = await ask("When must an insurer reply to a claim?", compose("new", NEW))
    assert r.behaviour is Behaviour.answer and r.answer is not None
    claim, cite = r.answer.claims[0], r.answer.citations[0]
    assert claim.basis is Basis.regulation_says and r.answer.outcome == "cannot_determine"
    assert cite.source_type is SourceType.regulation and cite.document_id is None
    assert (cite.version, cite.clause_ref, cite.page) == ("v2", "4.1", 2)
    assert cite.effective_from == date(2044, 1, 1) and cite.publisher
    assert "has changed since" not in r.message


async def test_past_date_shows_that_version_and_says_it_changed() -> None:
    question = "When had an insurer to reply to a claim on 3 March 2043?"
    r, gw = await ask(question, compose("old", OLD))
    assert r.answer is not None and r.answer.citations[0].version == "v1"
    note = "This is the version in force on 3 March 2043. It has changed since."
    assert note in r.answer.disclaimer and note in r.message
    assert "within thirty days" in str(gw.calls[-1].messages)
    assert "within fifteen days" not in str(gw.calls[-1].messages)


async def test_date_no_version_covers_abstains() -> None:
    r, _ = await ask("When had an insurer to reply to a claim on 3 March 2041?")
    assert r.behaviour is Behaviour.abstain and r.message == NO_VERSION_FOR_DATE


async def test_two_dates_cite_nothing_and_ask() -> None:
    r, gw = await ask("Claim of 3 March 2043 or 4 April 2043, when must the insurer reply?")
    assert r.behaviour is Behaviour.ask_clarification and r.message == UNCLEAR_QUESTION_DATE
    assert len(gw.calls) == 2


async def test_current_documents_are_cited_for_a_past_date() -> None:
    text = "A complaint about a claim goes to the grievance officer of the insurer."
    from guidance_domain import TemporalBasis

    lib = FakeLibrary([law("g", text, document="grievance", basis=TemporalBasis.current)])
    r, _ = await ask(
        "How did I complain about a claim of 3 March 2043?", compose("g", text), lib=lib
    )
    assert r.answer is not None and r.answer.citations[0].passage_id == "g"
    assert "has changed since" not in r.answer.disclaimer


async def test_figure_missing_from_the_quote_drops_the_claim() -> None:
    bad = compose("new", NEW, "The circular says an insurer is to reply within 7 days.")
    r, _ = await ask("When must an insurer reply to a claim?", bad, bad)
    assert r.behaviour is Behaviour.abstain


async def test_unnumbered_clause_is_never_offered() -> None:
    lib = FakeLibrary([law("new", NEW, clause=None)])
    r, gw = await ask("When must an insurer reply to a claim?", lib=lib)
    assert r.behaviour is Behaviour.abstain and len(gw.calls) == 2


async def test_two_dates_without_a_library_change_nothing() -> None:
    r, _ = await ask("Claim of 3 March 2043 or 4 April 2043, what then?", lib=FakeLibrary([]))
    assert r.behaviour is Behaviour.abstain and r.message != UNCLEAR_QUESTION_DATE
