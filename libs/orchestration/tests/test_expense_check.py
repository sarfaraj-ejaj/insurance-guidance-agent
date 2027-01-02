"""The expense check flow with fakes (fake data only, no model, no database)."""

import json
import logging
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from guidance_domain import (
    BillNoteCode,
    ExpenseAssessment,
    ExpenseCategory,
    ExpenseLine,
    ExpenseReason,
    ExpenseRequest,
    Outcome,
    Passage,
    SourceType,
    TemporalBasis,
)
from guidance_ingestion import segment_clauses
from guidance_ingestion.expense_fakes import EXPENSE_KINDS, ExpensePolicy, expense_policy
from guidance_ingestion.extract import ExtractedDocument, PageText
from guidance_llm import Completion, GatewayBusy, GatewayError, Message, Task
from guidance_orchestration import expense_check as flow
from guidance_orchestration.cache import TermCache
from guidance_orchestration.expense_check import (
    ExpenseDeps,
    ExpenseUnavailable,
    check_expenses,
)
from guidance_reasoning.expense_terms import clauses

USER = "user-secret-123"
POLICY = "doc-policy"
CLOCK = datetime(2027, 1, 2, tzinfo=UTC)


def rows_for(
    pages: list[str], doc_id: str = POLICY, *, source: str = "text_layer"
) -> list[dict[str, Any]]:
    doc = ExtractedDocument([PageText(i + 1, t) for i, t in enumerate(pages)])
    return [
        {
            "id": f"{doc_id}:{c.id}",
            "document_id": doc_id,
            "page": c.page,
            "heading": c.heading,
            "text": c.text,
            "text_source": source,
            "quality": "good",
        }
        for c in segment_clauses(doc)
    ]


def field_row(value: str, *, read_by: str = "text_layer") -> dict[str, Any]:
    return {
        "name": "sum_insured",
        "read_value": value,
        "read_by": read_by,
        "confidence": 0.9,
        "action": None,
        "user_value": None,
        "version": 0,
    }


class Documents:
    """Per-user documents; another user's id looks exactly like a missing one."""

    def __init__(self, user: str = USER) -> None:
        self.user = user
        self.docs: dict[str, dict[str, Any]] = {}
        self.fields: dict[str, list[dict[str, Any]]] = {}
        self.pages: dict[str, list[dict[str, Any]]] = {}
        self.rows: dict[str, list[dict[str, Any]]] = {}

    def add(
        self,
        doc_id: str,
        rows: list[dict[str, Any]],
        *,
        kind: str = "policy",
        status: str = "ready",
        sum_insured: str | None = None,
        unreadable: bool = False,
    ) -> "Documents":
        self.docs[doc_id] = {"id": doc_id, "kind": kind, "status": status, "sha256": f"h-{doc_id}"}
        self.rows[doc_id] = rows
        self.fields[doc_id] = [field_row(sum_insured)] if sum_insured else []
        self.pages[doc_id] = [{"page": 9, "quality": "unreadable"}] if unreadable else []
        return self

    async def get(self, user_id: str, doc_id: str) -> dict[str, Any] | None:
        return self.docs.get(doc_id) if user_id == self.user else None

    async def get_field_states(self, user_id: str, doc_id: str) -> list[dict[str, Any]]:
        return self.fields[doc_id] if user_id == self.user else []

    async def get_pages(self, user_id: str, doc_id: str) -> list[dict[str, Any]]:
        return self.pages[doc_id] if user_id == self.user else []

    async def list_document(self, user_id: str, document_id: str) -> list[dict[str, Any]]:
        return self.rows[document_id] if user_id == self.user else []


_BLOCK = re.compile(r"passage_id=(\S+) page=\S+\n(.*?)\n=====END", re.S)


def ideal_terms(user_message: str) -> list[dict[str, str]]:
    """Every clause the passages state, proposed the way a perfect model would."""
    out: list[dict[str, str]] = []
    for passage_id, text in _BLOCK.findall(user_message):
        flat = " ".join(text.split())
        for clause in clauses(text):
            for kind in clause.signals:
                for category in [c.value for c in clause.categories] or ["all"]:
                    out.append(
                        {
                            "term": str(kind),
                            "category": category,
                            "passage_id": passage_id,
                            "quote": flat[clause.start : clause.end],
                        }
                    )
    return out


class Model:
    def __init__(
        self, *, error: Exception | None = None, reply: Any = None, truncated: Any = "none"
    ) -> None:
        self.error = error
        self.reply = reply
        self.truncated = truncated
        self.calls: list[tuple[Task, list[Message], dict[str, Any] | None]] = []

    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        self.calls.append((task, list(messages), json_schema))
        assert timeout_s is not None and timeout_s <= 45
        assert max_tokens is not None
        if self.error is not None:
            raise self.error
        reply = self.reply
        if reply is None:
            reply = {"terms": ideal_terms(messages[-1].content)}
        parsed = reply if isinstance(reply, dict) else None
        return Completion(
            text=json.dumps(reply), parsed=parsed, model="fake", truncated=self.truncated
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] for _ in texts]


def make_deps(docs: Documents, model: Model | None = None, **kw: Any) -> ExpenseDeps:
    return ExpenseDeps(
        gateway=model or Model(),
        documents=docs,
        passages=docs,
        clock=lambda: CLOCK,
        **kw,
    )


def request(*lines: ExpenseLine, **kw: Any) -> ExpenseRequest:
    kw.setdefault("policy_document_id", POLICY)
    return ExpenseRequest(lines=list(lines) or [room("24000", 3)], **kw)


def room(amount: str, days: int) -> ExpenseLine:
    return ExpenseLine(category=ExpenseCategory.room_rent, amount=Decimal(amount), days=days)


def line(category: str, amount: str) -> ExpenseLine:
    return ExpenseLine(category=ExpenseCategory(category), amount=Decimal(amount))


CAP_PAGE = "1. Coverage and Limits\nRoom rent is covered up to Rs. 5,000 per day."


def simple(*pages: str, **kw: Any) -> Documents:
    return Documents().add(POLICY, rows_for(list(pages) or [CAP_PAGE]), **kw)


async def run(docs: Documents, req: ExpenseRequest | None = None, **kw: Any) -> ExpenseAssessment:
    return await check_expenses(user_id=USER, request=req or request(), deps=make_deps(docs, **kw))


async def failure(docs: Documents, req: ExpenseRequest | None = None, **kw: Any) -> str:
    with pytest.raises(ExpenseUnavailable) as exc:
        await run(docs, req, **kw)
    return exc.value.code


# ---- the result ------------------------------------------------------------------------------


async def test_cap_is_calculated_cited_and_rendered() -> None:
    result = await run(simple())

    [got] = result.lines
    assert got.outcome is Outcome.appears_covered_with_limits
    assert (got.limit_amount, got.above_limit) == (Decimal("15000.00"), Decimal("9000.00"))
    assert got.texts and result.disclaimer
    [cite] = result.citations
    assert cite.document_id == POLICY
    assert cite.source_type is SourceType.user_policy
    assert cite.id in got.citation_ids


async def test_schedule_document_is_cited_as_schedule_and_supplies_the_sum_insured() -> None:
    docs = simple("1. Coverage\nMedicines are covered.").add(
        "doc-sched",
        rows_for(["1. Limits\nRoom rent is covered up to 1% of the sum insured per day."], "s"),
        kind="other",
        sum_insured="Rs. 5,00,000",
    )
    docs.rows["doc-sched"] = [{**r, "document_id": "doc-sched"} for r in docs.rows["doc-sched"]]

    result = await run(docs, request(supporting_document_ids=["doc-sched"]))

    assert result.lines[0].limit_amount == Decimal("15000.00")
    [cite] = result.citations
    assert (cite.source_type, cite.document_id) == (SourceType.user_schedule, "doc-sched")


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (None, None),
        ("Rs. 5,00,000", "Rs. 7,50,000"),
        ("Rs. 5,00,000", "see the schedule"),
    ],
)
async def test_sum_insured_unknown_means_no_percent_figure(
    first: str | None, second: str | None
) -> None:
    page = "1. Limits\nRoom rent is covered up to 1% of the sum insured per day."
    docs = simple(page, sum_insured=first).add("doc-b", [], kind="other", sum_insured=second)

    result = await run(docs, request(supporting_document_ids=["doc-b"]))

    assert result.lines[0].limit_amount is None
    assert ExpenseReason.sum_insured_unknown in result.lines[0].reason_codes


async def test_unconfirmed_scan_reading_is_not_the_sum_insured() -> None:
    page = "1. Limits\nRoom rent is covered up to 1% of the sum insured per day."
    docs = simple(page)
    docs.fields[POLICY] = [field_row("Rs. 5,00,000", read_by="ocr")]

    result = await run(docs)

    assert result.lines[0].limit_amount is None


async def test_unreadable_page_blocks_a_plain_covered() -> None:
    docs = simple("1. Coverage\nMedicines are covered.", unreadable=True)

    result = await run(docs, request(line("medicines", "100")))

    assert result.lines[0].outcome is Outcome.cannot_determine
    assert BillNoteCode.unreadable_pages in {n.code for n in result.bill_notes}


async def test_silent_policy_makes_no_model_call() -> None:
    model = Model()
    docs = simple("1. About\nThis booklet was printed for tests.")

    result = await run(docs, model=model)

    assert model.calls == []
    assert result.lines[0].outcome is Outcome.cannot_determine


async def test_prompt_fences_the_passages_and_uses_the_terms_schema() -> None:
    model = Model()
    await run(simple(), model=model)

    [(task, messages, schema)] = model.calls
    assert task is Task.ANALYSE
    assert "UNTRUSTED_DOCUMENT" in messages[-1].content
    assert "untrusted" in messages[0].content.casefold() or "DATA" in messages[0].content
    assert schema is not None and schema["properties"]["terms"]["maxItems"] > 0
    assert "24000" not in messages[0].content + messages[-1].content  # no bill data
    assert USER not in messages[0].content + messages[-1].content


# ---- quotes safety would flag ----------------------------------------------------------------

PROMISE = "Room rent is limited to Rs. 5,000 a day and your claim will be approved."


async def test_a_flagged_limit_is_not_quoted_and_cannot_look_clear() -> None:
    docs = simple("1. Coverage\nRoom rent is covered.\nMedicines are covered.", PROMISE)

    result = await run(docs, request(room("24000", 3), line("medicines", "100")))

    room_line, medicines = result.lines
    assert room_line.outcome is Outcome.cannot_determine
    assert ExpenseReason.unaccounted_clause in room_line.reason_codes
    assert room_line.limit_amount is None
    assert medicines.outcome is Outcome.appears_covered
    assert not any("approved" in c.quote for c in result.citations)


# ---- failures: never a partial result --------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "code"),
    [
        (Model(error=GatewayBusy("busy")), "gateway_busy"),
        (Model(error=GatewayError("down")), "assessment_failed"),
        (Model(error=RuntimeError("boom")), "assessment_failed"),
        (Model(truncated="output"), "assessment_failed"),
        (Model(reply="not json"), "assessment_failed"),
        (Model(reply={"nope": 1}), "assessment_failed"),
    ],
)
async def test_any_model_failure_fails_the_request(model: Model, code: str) -> None:
    assert await failure(simple(), model=model) == code


async def test_too_many_passages_for_the_call_limit_fails_without_a_call() -> None:
    model = Model()
    filler = "Medicines are covered. " * 400
    docs = simple(*[f"{n}. Coverage\n{filler}" for n in range(1, 6)])

    assert await failure(docs, model=model) == "assessment_failed"
    assert model.calls == []


async def test_a_second_batch_failure_fails_the_whole_request() -> None:
    class Second(Model):
        async def complete(self, *args: Any, **kw: Any) -> Completion:
            if self.calls:
                raise GatewayError("down")
            return await super().complete(*args, **kw)

    model = Second()
    filler = "Medicines are covered. " * 300
    docs = simple(f"1. Coverage\n{filler}", f"2. Coverage\n{filler}")

    assert await failure(docs, model=model) == "assessment_failed"
    assert len(model.calls) == 1


async def test_no_time_left_fails_without_a_call() -> None:
    ticks = iter([0.0, 100.0, 100.0, 100.0])
    model = Model()

    code = await failure(simple(), model=model, monotonic=lambda: next(ticks))

    assert code == "assessment_failed"
    assert model.calls == []


async def test_a_safety_violation_fails_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    def render(a: ExpenseAssessment) -> ExpenseAssessment:
        return a.model_copy(update={"disclaimer": ""})

    monkeypatch.setattr(flow, "render_expense", render)

    assert await failure(simple()) == "assessment_failed"


# ---- documents -------------------------------------------------------------------------------


async def test_document_errors() -> None:
    other_user = Documents(user="someone-else").add(POLICY, rows_for([CAP_PAGE]))
    assert await failure(other_user) == "not_found"
    assert await failure(simple(), request(supporting_document_ids=["missing"])) == "not_found"
    assert await failure(simple(kind="bill")) == "policy_required"
    assert await failure(simple(status="queued")) == "policy_not_ready"
    with pytest.raises(ExpenseUnavailable) as exc:
        await run(other_user)
    assert exc.value.status == 404


# ---- cache and logs --------------------------------------------------------------------------


async def test_cache_skips_the_model_and_holds_no_quote_or_bill() -> None:
    cache, model, docs = TermCache(), Model(), simple()

    first = await run(docs, model=model, cache=cache)
    second = await run(docs, model=model, cache=cache)

    assert len(model.calls) == 1
    assert second == first
    held = repr(cache._store._data)  # pyright: ignore[reportPrivateUsage]
    assert "Room rent" not in held and "24000" not in held and USER not in held


async def test_cache_misses_when_the_document_changes() -> None:
    cache, model, docs = TermCache(), Model(), simple()
    await run(docs, model=model, cache=cache)
    docs.docs[POLICY]["sha256"] = "changed"

    await run(docs, model=model, cache=cache)

    assert len(model.calls) == 2


async def test_logs_hold_no_bill_data_or_text(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    await run(simple())
    with pytest.raises(ExpenseUnavailable):
        await run(simple(), model=Model(error=RuntimeError("Room rent 24000")))

    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "24000" not in logged and "Room rent" not in logged and "5,000" not in logged


# ---- regulation ------------------------------------------------------------------------------


def regulation_passage(**kw: Any) -> Passage:
    return Passage(
        **{
            "id": "lib.v2.1",
            "source_id": "reg-1",
            "title": "Invented circular",
            "text": "Every room rent limit must be shown in the policy schedule.",
            "source_type": SourceType.regulation,
            "version": "v2",
            "page": 1,
            "clause_ref": "1",
            "publisher": "Invented Authority",
            "reference_no": "FAKE/1",
            "effective_from": date(2026, 1, 1),
            **kw,
        }
    )


class Regulation:
    def __init__(self, *passages: Passage, basis: TemporalBasis = TemporalBasis.event_date) -> None:
        self.passages = list(passages)
        self.basis = basis
        self.as_of: list[date | None] = []

    async def search(self, query: str, *, filters: Any = None, k: int = 5) -> list[Passage]:
        if filters.temporal_basis is not self.basis:
            return []
        self.as_of.append(filters.as_of)
        return self.passages


async def test_regulation_is_quoted_beside_the_line_and_changes_nothing() -> None:
    req = request(room("24000", 3), line("medicines", "100"), admission_date=date(2026, 6, 1))
    plain = await run(simple(), req)
    source = Regulation(regulation_passage())

    result = await run(simple(), req, regulation=source)

    [cite] = [c for c in result.citations if c.source_type is SourceType.regulation]
    assert (cite.document_id, cite.version, cite.clause_ref) == (None, "v2", "1")
    assert cite.id in result.lines[0].citation_ids
    assert cite.id not in result.lines[1].citation_ids  # it does not name medicines
    assert result.lines[0].outcome is plain.lines[0].outcome
    assert result.lines[0].limit_amount == plain.lines[0].limit_amount
    assert set(source.as_of) == {date(2026, 6, 1)}


async def test_dated_regulation_needs_an_admission_date_in_force() -> None:
    source = Regulation(regulation_passage())
    assert len((await run(simple(), regulation=source)).citations) == 1
    assert source.as_of == []

    early = request(admission_date=date(2025, 1, 1))
    assert len((await run(simple(), early, regulation=source)).citations) == 1


async def test_regulation_failure_or_promise_is_left_out() -> None:
    class Broken(Regulation):
        async def search(self, query: str, **_: Any) -> list[Passage]:
            raise RuntimeError("down")

    promise = regulation_passage(text="Every room rent claim will definitely be approved.")
    for source in (Broken(), Regulation(promise, basis=TemporalBasis.current)):
        assert len((await run(simple(), regulation=source)).citations) == 1


# ---- every invented policy, with a perfect proposer ------------------------------------------


def fake_documents(policy: ExpensePolicy) -> Documents:
    pages = [
        "" if n + 1 in policy.unreadable_pages else text for n, text in enumerate(policy.pages)
    ]
    docs = Documents().add(
        POLICY,
        rows_for(pages, source="ocr" if policy.scanned else "text_layer"),
        unreadable=bool(policy.unreadable_pages),
    )
    docs.fields[POLICY] = [
        field_row(f"Rs. {policy.sum_insured}", read_by="ocr" if policy.scanned else "text_layer")
    ]
    return docs


@pytest.mark.parametrize("seed", [0, 1])
@pytest.mark.parametrize("kind", EXPENSE_KINDS)
async def test_invented_policies_end_to_end(kind: str, seed: int) -> None:
    policy = expense_policy(kind, seed)
    docs = fake_documents(policy)
    for bill in policy.bills:
        result = await run(docs, request(*bill.lines, admission_date=bill.admission_date))

        for got, truth in zip(result.lines, bill.truth, strict=True):
            assert (got.outcome, got.limit_amount, got.above_limit, got.copay_amount) == (
                truth.outcome,
                truth.limit_amount,
                truth.above_limit,
                truth.copay_amount,
            ), got.category
