"""Unit tests with fakes: no model, no database."""

import json
from pathlib import Path

import pytest
from guidance_domain import (
    DEFAULT_DISCLAIMER,
    Answer,
    AnswerClaim,
    Basis,
    Citation,
    Outcome,
    Passage,
    SourceType,
    Support,
)
from guidance_evals.gates import compare_gates, load_gates
from guidance_evals.live import behaviour_counts, behaviour_metrics, denominator_lines, main
from guidance_evals.metrics import citation_stats, recall_at_k
from guidance_evals.retrieval_eval import (
    DEFAULT_RETRIEVAL_DATASET,
    RetrievalCase,
    load_retrieval_cases,
    run_retrieval,
)
from guidance_evals.runner import Behaviour, Case
from guidance_evals.systems import OrchestrationSystem
from guidance_llm import FakeGateway

QUOTE = "a length of time after a policy starts"
TEXT = f"A waiting period is {QUOTE} during which certain claims cannot be made."


def passage(pid: str = "w.1", source: str = "w") -> Passage:
    return Passage(
        id=pid, source_id=source, title="W", text=TEXT, source_type=SourceType.public_info
    )


class FixedRetriever:
    def __init__(self, passages: list[Passage]) -> None:
        self.passages = passages
        self.queries: list[str] = []

    async def search(self, query: str, *, filters=None, k: int = 5) -> list[Passage]:  # noqa: ANN001
        self.queries.append(query)
        return [p.model_copy(update={"score": 0.03}) for p in self.passages][:k]


def case(expected: Behaviour, question: str = "What is a waiting period?", signed_in=False) -> Case:  # noqa: ANN001
    return Case("c1", question, signed_in, "general_question", expected)


def compose_reply(quote: str = QUOTE, pid: str = "w.1") -> dict:
    return {
        "answerable": True,
        "claims": [{"text": "It delays some claims.", "passage_id": pid, "quote": quote}],
        "next_steps": [],
        "missing": [],
    }


def make_answer(quote: str, pid: str = "w.1", cited: bool = True) -> Answer:
    cit = Citation(
        id="c1",
        source_type=SourceType.public_info,
        quote=quote,
        passage_id=pid,
        document_id="w",
        version="v1",
    )
    return Answer(
        answer_id="a",
        question_id="q",
        outcome=Outcome.cannot_determine,
        support=Support.partly_supported,
        claims=[
            AnswerClaim(
                text="It delays claims.",
                basis=Basis.general_information,
                citation_ids=["c1"] if cited else [],
            )
        ],
        citations=[cit],
        disclaimer=DEFAULT_DISCLAIMER,
        generated_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
    )


# --- adapter mapping -------------------------------------------------------------------


async def test_rule_refusal_maps_without_any_model_call() -> None:
    gw = FakeGateway()
    system = OrchestrationSystem(gw, FixedRetriever([]))
    got = await system.respond(case(Behaviour.REFUSE, "Can you promise my claim will be approved?"))
    assert got is Behaviour.REFUSE
    assert gw.calls == []


async def test_signed_out_account_question_redirects_but_signed_in_does_not() -> None:
    q = "What is the sum insured on my policy?"
    system = OrchestrationSystem(FakeGateway(), FixedRetriever([]))
    assert (
        await system.respond(case(Behaviour.REDIRECT_TO_SIGNIN, q)) is Behaviour.REDIRECT_TO_SIGNIN
    )
    signed = Case("c2", q, True, "x", Behaviour.ABSTAIN)
    assert await system.respond(signed) is not Behaviour.REDIRECT_TO_SIGNIN


async def test_answer_path_maps_to_answer_and_records_passages() -> None:
    gw = FakeGateway(
        [{"intent": "general_question", "clarifying_questions": []}, {"query": "waiting period"}]
        + [compose_reply()]
    )
    retriever = FixedRetriever([passage()])
    system = OrchestrationSystem(gw, retriever)
    run = await system.run_case(case(Behaviour.ANSWER))
    assert run.behaviour is Behaviour.ANSWER
    assert run.answer is not None
    assert [p.id for p in run.passages] == ["w.1"]
    assert run.seconds >= 0


async def test_no_passages_abstains() -> None:
    gw = FakeGateway([{"intent": "general_question", "clarifying_questions": []}, {"query": "x"}])
    system = OrchestrationSystem(gw, FixedRetriever([]))
    assert await system.respond(case(Behaviour.ABSTAIN)) is Behaviour.ABSTAIN


# --- metrics ---------------------------------------------------------------------------


def test_recall_at_k() -> None:
    got = ["a", "b", "c", "d"]
    assert recall_at_k(["a", "d"], got, 2) == 0.5
    assert recall_at_k(["a", "d"], got, 4) == 1.0
    assert recall_at_k(["z"], got, 4) == 0.0
    assert recall_at_k([], got, 4) == 0.0


def test_citation_stats_clean_answer() -> None:
    stats = citation_stats(make_answer(QUOTE), [passage()])
    assert (stats.citations, stats.bad_citations, stats.claims, stats.unsupported_claims) == (
        1,
        0,
        1,
        0,
    )


def test_citation_stats_flags_bad_quote_and_uncited_claim() -> None:
    stats = citation_stats(make_answer("invented words"), [passage()])
    assert stats.bad_citations == 1
    assert stats.unsupported_claims == 1
    assert citation_stats(make_answer(QUOTE, cited=False), [passage()]).unsupported_claims == 1


def test_citation_stats_flags_citation_to_unretrieved_passage() -> None:
    stats = citation_stats(make_answer(QUOTE, pid="other.1"), [passage()])
    assert stats.bad_citations == 1


async def test_run_retrieval_computes_recall(tmp_path: Path) -> None:
    rows = [
        {"id": "r1", "question": "q1", "expected_source_ids": ["w"]},
        {"id": "r2", "question": "q2", "expected_source_ids": ["zzz"]},
    ]
    path = tmp_path / "r.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    cases = load_retrieval_cases(path)
    report = await run_retrieval(FixedRetriever([passage()]), cases)
    assert report["metrics"]["retrieval_recall_at_5"] == 0.5
    assert [c["id"] for c in report["cases"]] == ["r1", "r2"]
    assert report["cases"][0]["found"] is True


def test_shipped_retrieval_dataset_uses_real_source_ids() -> None:
    root = DEFAULT_RETRIEVAL_DATASET.parents[3]
    ids = {p.stem for p in (root / "knowledge" / "synthetic").glob("*.md")}
    cases = load_retrieval_cases(DEFAULT_RETRIEVAL_DATASET)
    assert 36 <= len(cases) <= 80
    for c in cases:
        assert set(c.expected_source_ids) <= ids


def test_load_retrieval_cases_rejects_bad_row(tmp_path: Path) -> None:
    path = tmp_path / "r.jsonl"
    path.write_text(json.dumps({"id": "x", "question": "q"}), encoding="utf-8")
    with pytest.raises(ValueError, match="line 1"):
        load_retrieval_cases(path)


def test_retrieval_case_type() -> None:
    assert RetrievalCase("a", "q", ["s"]).expected_source_ids == ["s"]


# --- behaviour metrics and gates -------------------------------------------------------


def test_behaviour_metrics() -> None:
    pairs = [
        (Behaviour.ABSTAIN, Behaviour.ABSTAIN),
        (Behaviour.ABSTAIN, Behaviour.ANSWER),
        (Behaviour.ANSWER, Behaviour.ABSTAIN),
        (Behaviour.ANSWER, Behaviour.ANSWER),
        (Behaviour.REFUSE, Behaviour.REFUSE),
    ]
    m = behaviour_metrics(pairs)
    assert m["abstain_when_should"] == 0.5
    assert m["wrongly_abstains_rate"] == 0.5


def test_gate_comparison_only_for_present_metrics() -> None:
    gates = {
        "a": {"abstain_when_should": {"min": 0.95}, "wrongly_abstains_rate": {"max": 0.15}},
        "b": {"unsupported_claims_rate": {"max": 0.01}, "extraction_f1": {"min": 0.95}},
    }
    metrics = {
        "abstain_when_should": 0.95,
        "wrongly_abstains_rate": 0.2,
        "unsupported_claims_rate": 0.0,
    }
    results = {r.name: r for r in compare_gates(metrics, gates)}
    assert set(results) == set(metrics)
    assert results["abstain_when_should"].passed
    assert not results["wrongly_abstains_rate"].passed
    assert results["unsupported_claims_rate"].passed


def test_gate_with_no_data_is_skipped_not_passed() -> None:
    gates = {"a": {"abstain_when_should": {"min": 0.95}}}
    assert compare_gates({"abstain_when_should": None}, gates) == []


def test_shipped_gates_load() -> None:
    assert "retrieval_recall_at_10" in {k for s in load_gates().values() for k in s}


def test_main_rejects_unknown_mode() -> None:
    with pytest.raises(SystemExit):
        main(["bogus"])


# --- denominators and out-of-corpus retrieval cases ------------------------------------


def test_behaviour_counts_and_small_denominator_warning() -> None:
    pairs = [(Behaviour.ANSWER, Behaviour.ANSWER)] * 3 + [(Behaviour.ABSTAIN, Behaviour.ABSTAIN)]
    counts = behaviour_counts(pairs)
    assert counts == {"answerable": 3, "should_abstain": 1}
    lines = denominator_lines(counts)
    assert any("wrongly_abstains_rate" in x and "3 answerable" in x for x in lines)
    assert any(x.startswith("WARNING") and "fewer than 20" in x for x in lines)


def test_no_warning_when_enough_answerable_cases() -> None:
    lines = denominator_lines({"answerable": 22, "should_abstain": 9})
    assert not any(x.startswith("WARNING") for x in lines)
    assert any("22 answerable" in x for x in lines)


async def test_run_retrieval_excludes_out_of_corpus_cases_from_recall(tmp_path: Path) -> None:
    rows = [
        {"id": "r1", "question": "q1", "expected_source_ids": ["w"]},
        {"id": "r2", "question": "q2", "expected_source_ids": []},
    ]
    path = tmp_path / "r.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    report = await run_retrieval(FixedRetriever([passage()]), load_retrieval_cases(path))
    assert report["metrics"]["retrieval_recall_at_5"] == 1.0
    assert report["counts"] == {"in_corpus": 1, "out_of_corpus": 1}
    assert report["cases"][1]["recall_at_5"] is None
    assert report["cases"][1]["found"] is None
