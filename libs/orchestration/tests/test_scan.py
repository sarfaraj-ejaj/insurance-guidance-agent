"""Slice 6: text read from a scan is labelled, noticed and never computed from (fake data only)."""

from typing import Any

import pytest
from guidance_domain import Basis, ClaimType, ItemCategory, Outcome, Passage, TextSource
from guidance_ingestion.claim_fakes import claim_policy
from guidance_llm import FakeGateway, Task
from guidance_orchestration.claims import (
    claim_scan_notices,
    generate_claim_plan,
    item_from_row,
    item_rows,
)
from guidance_orchestration.private_adapters import PgFieldsProvider
from guidance_orchestration.private_chat import MISSING_CONFIRM_START, PrivateDeps
from guidance_orchestration.private_passages import row_to_passage
from guidance_reasoning import SCAN_NOTICE, UNREADABLE_PAGES_NOTICE, render

from .claim_support import DOC as CLAIM_DOC
from .claim_support import USER as CLAIM_USER
from .claim_support import make_deps, policy_passages, to_dates
from .test_claims import FULL
from .test_private_chat import (
    COVER_Q,
    DOC,
    GENERAL,
    NO_OPP,
    Q1,
    REWRITE,
    WAIT_FINDINGS,
    WAIT_PASSAGE,
    FakeFields,
    FakeRetriever,
    analysis,
    ask,
    compose,
    mk,
)

WAIT_Q_TEXT = "I need knee surgery on 20 January 2027. Has my waiting period ended?"


def scan(p: Passage, quality: str = "good") -> Passage:
    return p.model_copy(update={"text_source": TextSource.ocr, "quality": type(p.quality)(quality)})


def everything(answer: Any) -> str:
    return " ".join(
        [*(c.text for c in answer.claims), *answer.assumptions, *answer.missing] + answer.next_steps
    )


def test_row_to_passage_carries_source_and_quality() -> None:
    row = {"id": "p", "document_id": "d", "text": "t", "text_source": "ocr", "quality": "poor"}
    p = row_to_passage(row)
    assert (p.text_source, p.quality) == ("ocr", "poor")
    old = row_to_passage({"id": "p", "document_id": "d", "text": "t"})
    assert (old.text_source, old.quality) == ("text_layer", "good")


# ---- fields ----------------------------------------------------------------------------------


class StateStore:
    def __init__(self, states: list[dict], pages: list[dict] | None = None) -> None:
        self.states, self.pages = states, pages or []

    async def get_field_states(self, user_id: str, doc_id: str) -> list[dict]:
        return self.states

    async def get_pages(self, user_id: str, doc_id: str) -> list[dict]:
        return self.pages


def state(name: str, read_by: str = "ocr", action: str | None = None, user: str | None = None):  # noqa: ANN201
    return {
        "name": name,
        "read_value": "01/12/2026",
        "read_by": read_by,
        "confidence": 99.0,
        "page": 1,
        "quote": "q",
        "action": action,
        "user_value": user,
        "version": 0 if action is None else 1,
    }


@pytest.mark.parametrize(
    ("row", "value", "needs"),
    [
        (state("policy_start_date"), None, True),
        (state("product_name"), None, False),
        (state("policy_start_date", "text_layer"), "01/12/2026", False),
        (state("policy_start_date", action="confirmed", user="01/12/2026"), "01/12/2026", False),
        (state("policy_start_date", action="corrected", user="02/12/2026"), "02/12/2026", False),
        (state("policy_start_date", "text_layer", action="rejected"), None, False),
    ],
)
async def test_provider_returns_usable_values_only(row, value, needs) -> None:  # noqa: ANN001
    got = (await PgFieldsProvider(StateStore([row])).get_fields("u", "d"))[0]  # type: ignore[arg-type]
    assert got["value"] == value and got["needs_confirmation"] is needs
    assert got["from_user"] is (row["user_value"] is not None)


async def test_provider_reports_unreadable_pages() -> None:
    bad = PgFieldsProvider(StateStore([], [{"page": 2, "quality": "unreadable"}]))  # type: ignore[arg-type]
    ok = PgFieldsProvider(StateStore([], [{"page": 2, "quality": "poor"}]))  # type: ignore[arg-type]
    assert await bad.has_unreadable_pages("u", "d")
    assert not await ok.has_unreadable_pages("u", "d")


# ---- chat ------------------------------------------------------------------------------------


async def test_scanned_answer_is_labelled_and_uses_no_model_wording() -> None:
    gw = FakeGateway(
        [GENERAL, REWRITE, analysis("appears_covered", ("p1", Q1, "covers")), NO_OPP]
    )  # no COMPOSE call for scanned findings
    r, _ = await ask(gw, [scan(mk("p1", COVER_Q))])
    assert r.answer is not None and r.answer.outcome is Outcome.appears_covered
    assert [c.read_by for c in r.answer.citations] == [TextSource.ocr]
    assert SCAN_NOTICE in r.answer.disclaimer and SCAN_NOTICE in r.message
    assert r.notices == [SCAN_NOTICE]
    text = everything(r.answer)
    assert "our reading of page 3 of your scan" in text.lower()
    assert "policy text you uploaded" not in text and "policy text you uploaded" not in r.message
    assert Task.COMPOSE not in [c.task for c in gw.calls]


async def test_text_layer_answer_has_no_notice() -> None:
    gw = FakeGateway(
        [GENERAL, REWRITE, analysis("appears_covered", ("p1", Q1, "covers")), NO_OPP, compose()]
    )
    r, _ = await ask(gw, [mk("p1", COVER_Q)])
    assert r.answer is not None and r.notices == []
    assert SCAN_NOTICE not in r.answer.disclaimer


USER_START = [{"name": "policy_start_date", "value": "01/12/2026", "from_user": True}]


async def test_no_calculation_from_a_scanned_waiting_clause() -> None:
    gw = FakeGateway([GENERAL, REWRITE, analysis("appears_covered", *WAIT_FINDINGS)])
    r, _ = await ask(gw, [scan(mk("p1", WAIT_PASSAGE))], WAIT_Q_TEXT, USER_START)
    assert r.answer is not None and r.calculation_count == 0
    assert r.answer.outcome is Outcome.cannot_determine
    assert "read from a scan" in r.answer.missing[0]
    assert "2027" not in everything(r.answer) and SCAN_NOTICE in r.answer.disclaimer


async def test_challenge_hit_from_a_scan_is_labelled() -> None:
    excl = "Maternity expenses are not covered under this policy."
    cover = "Maternity expenses are covered up to Rs. 40,000 per policy year."
    gw = FakeGateway(
        [
            GENERAL,
            REWRITE,
            analysis("appears_not_covered", ("p2", excl, "excludes")),
            {"found": True, "passage_id": "p1", "quote": cover},
        ]
    )
    r, _ = await ask(
        gw, [scan(mk("p1", cover)), mk("p2", excl, page=4)], "Are maternity expenses covered?"
    )
    assert r.answer is not None and r.answer.outcome is Outcome.cannot_determine
    assert sorted(c.read_by for c in r.answer.citations) == ["ocr", "text_layer"]
    assert SCAN_NOTICE in r.answer.disclaimer


async def test_poor_scan_alone_supports_no_outcome() -> None:
    gw = FakeGateway([GENERAL, REWRITE, analysis("appears_covered", ("p1", Q1, "covers"))])
    r, _ = await ask(gw, [scan(mk("p1", COVER_Q), "poor")])
    assert r.answer is not None and r.answer.outcome is Outcome.cannot_determine
    assert "hard to read" in r.answer.missing[0]


async def test_unconfirmed_start_date_asks_for_confirmation() -> None:
    pending = [{"name": "policy_start_date", "value": None, "needs_confirmation": True}]
    gw = FakeGateway([GENERAL, REWRITE, analysis("appears_covered", *WAIT_FINDINGS), compose()])
    r, _ = await ask(gw, [mk("p1", WAIT_PASSAGE)], WAIT_Q_TEXT, pending)
    assert r.answer is not None and r.calculation_count == 0
    assert r.answer.outcome is Outcome.cannot_determine
    assert r.answer.missing == [MISSING_CONFIRM_START]


async def test_another_documents_date_does_not_stand_in_for_an_unconfirmed_one() -> None:
    class PerDoc(FakeFields):
        async def get_fields(self, user_id, document_id):  # noqa: ANN001, ANN201
            if document_id == DOC:
                return [{"name": "policy_start_date", "value": None, "needs_confirmation": True}]
            return [{"name": "policy_start_date", "value": "01/12/2020"}]

    other = mk("p2", "Knee surgery notes.").model_copy(update={"source_id": "zzz"})
    gw = FakeGateway([GENERAL, REWRITE, analysis("appears_covered", *WAIT_FINDINGS), compose()])
    from guidance_orchestration.private_chat import answer_private_question

    deps = PrivateDeps(gw, FakeRetriever([mk("p1", WAIT_PASSAGE), other]), PerDoc())
    r = await answer_private_question(user_id="u", question=WAIT_Q_TEXT, deps=deps)
    assert r.answer is not None and r.calculation_count == 0
    assert r.answer.missing == [MISSING_CONFIRM_START]


async def test_confirmed_start_date_is_used_and_said_to_be_the_users() -> None:
    gw = FakeGateway(
        [GENERAL, REWRITE, analysis("cannot_determine", *WAIT_FINDINGS), NO_OPP, compose()]
    )
    r, _ = await ask(gw, [mk("p1", WAIT_PASSAGE)], WAIT_Q_TEXT, USER_START)
    assert r.answer is not None and r.calculation_count == 1
    calc = [c for c in r.answer.claims if c.basis is Basis.calculated][0]
    assert "you confirmed" in calc.text and "you confirmed" in r.answer.assumptions[0]


class UnreadableFields(FakeFields):
    async def has_unreadable_pages(self, user_id: str, document_id: str) -> bool:
        return True


@pytest.mark.parametrize("passages", [[mk("p1", COVER_Q)], []])
async def test_unreadable_pages_are_announced(passages: list[Passage]) -> None:
    from guidance_orchestration.private_chat import answer_private_question

    gw = FakeGateway(
        [GENERAL, REWRITE, analysis("appears_covered", ("p1", Q1, "covers")), NO_OPP, compose()]
    )
    deps = PrivateDeps(gw, FakeRetriever(passages), UnreadableFields())
    r = await answer_private_question(
        user_id="u", question="Is my knee surgery covered?", deps=deps, document_ids=[DOC]
    )
    assert r.notices == [UNREADABLE_PAGES_NOTICE] and UNREADABLE_PAGES_NOTICE in r.message
    if r.answer is not None:
        assert UNREADABLE_PAGES_NOTICE in r.answer.disclaimer


# ---- claims ----------------------------------------------------------------------------------


async def test_scanned_claim_plan_has_no_dates_and_round_trips_with_the_label() -> None:
    policy = claim_policy("standard", 0)
    passages = [scan(p) for p in policy_passages(policy)]
    deps, _, _ = make_deps(policy, users={CLAIM_USER: passages})
    result = await generate_claim_plan(
        user_id=CLAIM_USER,
        claim_type=ClaimType.reimbursement,
        document_ids=[CLAIM_DOC],
        dates=to_dates(FULL),
        deps=deps,
    )
    cited = [i for i in result.items if i.citation]
    assert cited and all(i.citation.read_by is TextSource.ocr for i in cited if i.citation)
    assert all(i.rule is None and i.due_date is None for i in result.items)
    assert result.notices == [SCAN_NOTICE]

    rows = item_rows(result.items, primary_document_id=CLAIM_DOC)
    assert {r["text_source"] for r in rows if r["quote"]} == {"ocr"}
    back = [item_from_row({**r, "id": str(n)}) for n, r in enumerate(rows)]
    assert [b.citation.read_by for b in back if b.citation] == [TextSource.ocr] * len(cited)
    assert claim_scan_notices(back) == [SCAN_NOTICE]
    assert claim_scan_notices(back, [{"quality": "unreadable"}]) == [
        SCAN_NOTICE,
        UNREADABLE_PAGES_NOTICE,
    ]
    deadline = [b for b in back if b.category is ItemCategory.deadline and b.found]
    assert deadline and all("scan" in (render(b).due_note or "") for b in deadline)


def test_a_stored_date_on_a_scanned_row_is_never_read_back() -> None:
    row = {
        "id": "1",
        "item_code": "submission_window",
        "category": "deadline",
        "found": True,
        "label_code": "submission_window",
        "basis": "policy_says",
        "document_id": "d",
        "page": 1,
        "quote": "Submit within 30 days of discharge.",
        "rule": {"unit": "days"},
        "due_date": "2027-01-01",
        "text_source": "ocr",
    }
    item = item_from_row(row)
    assert item.due_date is None and item.rule is None
    assert item_rows([item], primary_document_id="d")[0]["text_source"] == "ocr"
