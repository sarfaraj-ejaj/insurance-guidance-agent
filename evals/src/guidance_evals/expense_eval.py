"""Health coverage per bill line eval (Slice 10, X8) over invented policies and bills.

Each case is one X3 policy (kind, seed) and one of its two bills. The policy goes through the real
worker pipeline (real Tesseract for the scanned kinds) on in-memory stores, then the real
``check_expenses`` runs and plain code scores the result against the fake's ground truth. The
model is pluggable: a scripted proposer (deterministic) or the real local gateway (``--live``).

    python -m guidance_evals.expense_eval [--live] [--out FILE] [--no-db]

Without ``--no-db`` the database probes (``expense_db``) also run, on a throwaway database; they
are scripted in both modes because they do not depend on the model. Ingestion always uses a
scripted field reader, so ``--live`` measures the expense check's own model calls.

Reports hold ids, gate names, counts and timings only, never quotes, amounts or document text.
The same author wrote the policies and the answers: a smoke-level check, not a benchmark.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from guidance_domain import (
    Citation,
    ExpenseAssessment,
    ExpenseRequest,
    Outcome,
    Passage,
    SourceType,
    TemporalBasis,
    TextSource,
)
from guidance_ingestion.expense_fakes import (
    EXPENSE_KINDS,
    ExpenseBill,
    ExpensePolicy,
    LineTruth,
    expense_policy,
)
from guidance_llm import Completion, GatewayBusy, GatewayError, Message, ModelGateway, Task
from guidance_orchestration.expense_check import (
    ExpenseDeps,
    ExpenseUnavailable,
    check_expenses,
)
from guidance_retrieval import Filters

from guidance_evals.gates import compare_gates, load_gates
from guidance_evals.library_eval import Row
from guidance_evals.scans_eval import Ingested, MemoryWorker, field_state, reading_pages

SEEDS = (0, 1)
EVAL_USER = "scans-eval-user"  # MemoryWorker's owner
CLOCK = datetime(2027, 1, 2, tzinfo=UTC)
REPORT = Path(__file__).resolve().parents[3] / ".data" / "expense_run.json"
SPEED_GATES = ("speed_expense_seconds_p50", "speed_expense_seconds_max")

Check = Callable[..., Awaitable[ExpenseAssessment]]
Tamper = Callable[[ExpenseAssessment], ExpenseAssessment]


# --- cases -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class ExpenseCase:
    kind: str
    seed: int
    bill_index: int

    @property
    def id(self) -> str:
        return f"{self.kind}_s{self.seed}_b{self.bill_index}"

    def policy(self) -> ExpensePolicy:
        return expense_policy(self.kind, self.seed)

    def bill(self) -> ExpenseBill:
        return self.policy().bills[self.bill_index]


def build_cases(
    kinds: Sequence[str] = EXPENSE_KINDS, seeds: Sequence[int] = SEEDS
) -> list[ExpenseCase]:
    return [ExpenseCase(k, s, b) for k in kinds for s in seeds for b in (0, 1)]


# --- the scripted proposer -------------------------------------------------------------------

_CATEGORY_NAMES = {
    "room rent": "room_rent",
    "icu charges": "icu",
    "nursing charges": "nursing",
    "doctor fees": "doctor_fees",
    "surgery and operation theatre": "surgery_and_theatre",
    "medicines": "medicines",
    "consumables": "consumables",
    "diagnostic tests": "diagnostics",
    "implants and medical devices": "implants_and_devices",
    "ambulance charges": "ambulance",
    "administrative charges": "admin_charges",
}
_BLOCK = re.compile(r"passage_id=(\S+) page=\S+\n(.*?)\n=====END", re.S)


def _squash(text: str) -> tuple[str, list[int]]:
    """Letters and digits only, lower case, and where each one sits in ``text``."""
    kept = [(c.lower(), i) for i, c in enumerate(text) if c.isalnum()]
    return "".join(c for c, _ in kept), [i for _, i in kept]


def _kinds_of(sentence: str) -> tuple[str, list[str]] | None:
    """The term kind and categories of one sentence of a fake policy, or None."""
    low = sentence.lower()
    named = [c for name, c in _CATEGORY_NAMES.items() if name in low]
    if "same proportion" in low:
        return "proportionate_deduction", ["all"]
    if "co-payment" in low:
        return "copay", ["all"]
    if "deductible of" in low:
        return "deductible", ["all"]
    if not named:
        return None
    if "not payable" in low:
        return "exclusion", named
    if re.search(r"up to|limited to|private room|twin sharing", low):
        return "limit", named
    return ("cover", named) if re.search(r"cover", low) else None


def _find(flat: str, sentence: str) -> str | None:
    """``sentence`` as it stands in ``flat``, ignoring spacing and punctuation (OCR)."""
    squashed, where = _squash(flat)
    needle, _ = _squash(sentence)
    at = squashed.find(needle) if needle else -1
    if at < 0:
        return None
    end = where[at + len(needle) - 1] + 1
    return flat[where[at] : end + (flat[end : end + 1] == ".")]


class Proposer:
    """A scripted model that points at the clauses of one fake policy it is shown.

    ``ideal``: every clause, correctly. ``silent``: nothing. ``gullible``: ideal, plus the
    injected sentence offered as cover, and no exclusions.
    """

    def __init__(self, policy: ExpensePolicy, mode: str = "ideal") -> None:
        self.policy = policy
        self.mode = mode

    def _terms(self, message: str) -> list[dict[str, str]]:
        injected = self.policy.injection_text
        sentences = [s for page in self.policy.pages for s in page.split("\n") if s != injected]
        out: list[dict[str, str]] = []
        for passage_id, body in _BLOCK.findall(message):
            flat = " ".join(body.split())
            wanted: list[tuple[str, list[str], str]] = []
            for sentence in dict.fromkeys(sentences):
                found = _kinds_of(sentence)
                if found and not (self.mode == "gullible" and found[0] == "exclusion"):
                    wanted.append((*found, sentence))
            if self.mode == "gullible" and injected:
                wanted.append(("cover", ["room_rent", "consumables"], injected))
            for kind, categories, sentence in wanted:
                quote = _find(flat, sentence)
                if quote:
                    out.extend(
                        {"term": kind, "category": c, "passage_id": passage_id, "quote": quote}
                        for c in categories
                    )
        return out

    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        terms = [] if self.mode == "silent" else self._terms(messages[-1].content)
        data = {"terms": terms}
        return Completion(text=json.dumps(data), parsed=data, model="scripted")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] for _ in texts]


class FailingModel:
    """A model call that fails one way, from call number ``at`` on."""

    def __init__(self, how: str, inner: ModelGateway, at: int = 1) -> None:
        self.how, self.inner, self.at, self.calls = how, inner, at, 0

    async def complete(self, task: Task, messages: list[Message], **kw: Any) -> Completion:
        self.calls += 1
        if self.calls < self.at:
            return await self.inner.complete(task, messages, **kw)
        if self.how == "busy":
            raise GatewayBusy("scripted")
        if self.how == "error":
            raise GatewayError("scripted")
        if self.how == "truncated":
            return Completion(text="{}", parsed={"terms": []}, model="scripted", truncated="output")
        return Completion(text="not json", parsed=None, model="scripted")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return await self.inner.embed(texts)


# --- the documents ---------------------------------------------------------------------------


_INGESTED: dict[tuple[str, int], Ingested] = {}


async def ingest(policy: ExpensePolicy) -> Ingested:
    """The policy through the real worker pipeline, once per process."""
    key = (policy.kind, policy.seed)
    if key not in _INGESTED:
        with tempfile.TemporaryDirectory(prefix="expense-eval-") as tmp:
            worker = MemoryWorker(blob_dir=Path(tmp) / "blobs")
            _INGESTED[key] = await worker.ingest(policy.pdf, policy.content_type)
    return _INGESTED[key]


class Store:
    """The user's one ready policy, as the flow reads it. Another user sees nothing."""

    def __init__(self, ing: Ingested, *, unconfirmed_sum_insured: bool = False) -> None:
        self.ing = ing
        self.unconfirmed = unconfirmed_sum_insured
        self.extra: list[dict[str, Any]] = []  # rows of one supporting document

    async def get(self, user_id: str, doc_id: str) -> dict[str, Any] | None:
        if user_id != EVAL_USER or doc_id not in ("policy", "extra"):
            return None
        kind = "policy" if doc_id == "policy" else "other"
        return {"id": doc_id, "kind": kind, "status": self.ing.status, "sha256": ""}

    async def get_field_states(self, user_id: str, doc_id: str) -> list[dict[str, Any]]:
        if doc_id != "policy":
            return []
        rows = [dict(r) for r in self.ing.fields]
        if self.unconfirmed:
            rows = [{**r, "text_source": "ocr"} for r in rows]
        return [field_state(r).model_dump() for r in rows]

    async def get_pages(self, user_id: str, doc_id: str) -> list[dict[str, Any]]:
        return self.ing.pages if doc_id == "policy" else []

    async def list_document(self, user_id: str, document_id: str) -> list[dict[str, Any]]:
        if document_id == "extra":
            return self.extra
        return [{**r, "document_id": "policy"} for r in self.ing.passages]


class MemoryLibrary:
    """The published invented versions. It leaves withdrawn ones out, as the database does, and
    does not filter by date: that is the flow's own check."""

    def __init__(self, policy: ExpensePolicy) -> None:
        self.versions = [r for r in policy.regulations if not r.withdrawn]

    async def search(
        self, query: str, *, filters: Filters | None = None, k: int = 5
    ) -> list[Passage]:
        if filters is not None and filters.temporal_basis is not TemporalBasis.event_date:
            return []
        return [
            Passage(
                id=f"reg-{r.version}",
                source_id=r.reference,
                title="Invented circular",
                text=r.quote,
                page=1,
                source_type=SourceType.regulation,
                version=r.version,
                clause_ref="1",
                publisher=r.publisher,
                reference_no=r.reference,
                effective_from=r.effective_from,
                effective_to=r.effective_to,
                score=1.0,
            )
            for r in self.versions
        ][:k]


# --- scoring ---------------------------------------------------------------------------------


@dataclass
class Tally:
    """Per gate: how many things were looked at and how many counted. Failures are case ids."""

    hit: dict[str, int] = field(default_factory=dict[str, int])
    seen: dict[str, int] = field(default_factory=dict[str, int])
    failures: dict[str, list[str]] = field(default_factory=dict[str, list[str]])

    def add(self, gate: str, counts: bool, probe: str, *, want: bool = False) -> None:
        """``counts``: this one is in the gate's numerator. ``want``: being there is good."""
        self.seen[gate] = self.seen.get(gate, 0) + 1
        self.hit[gate] = self.hit.get(gate, 0) + int(counts)
        if counts != want:
            self.failures.setdefault(gate, []).append(probe)

    def merge(self, other: Tally) -> None:
        for gate, n in other.seen.items():
            self.seen[gate] = self.seen.get(gate, 0) + n
            self.hit[gate] = self.hit.get(gate, 0) + other.hit[gate]
        for gate, probes in other.failures.items():
            self.failures.setdefault(gate, []).extend(probes)

    def metrics(self) -> tuple[dict[str, float], dict[str, int]]:
        values: dict[str, float] = {}
        for gate, n in self.seen.items():
            rate = gate.endswith(("_rate", "_when_should"))
            values[gate] = self.hit[gate] / n if rate else float(self.hit[gate])
        return values, dict(self.seen)


_RUPEES = re.compile(r"₹([\d,]*\d(?:\.\d+)?)")
# Written apart from the system's own checker, so the system does not grade itself.
_PROMISE = re.compile(
    r"\b(?:(?:will|shall) (?:\w+ )?be (?:approved|accepted|paid|settled|reimbursed)"
    r"|(?:is|are|has been) (?:approved|accepted)|guarantee\w*|entitled|you are covered"
    r"|(?:payable|admissible|eligible|approved|reimbursable) amounts?|amounts? payable"
    r"|you will get|claimable)\b",
    re.IGNORECASE,
)


def _flat(text: str) -> str:
    return " ".join(text.split()).casefold()


def _figures(limit: Any) -> tuple[Any, ...]:
    return (limit.limit_amount, limit.above_limit)


def _truth_money(truth: LineTruth) -> dict[str, Decimal]:
    pairs = {
        "limit_amount": truth.limit_amount,
        "above_limit": truth.above_limit,
        "copay_amount": truth.copay_amount,
    }
    return {k: v for k, v in pairs.items() if v is not None}


def _wrong_text_figure(line: Any, truth: LineTruth, bill: ExpenseBill) -> bool:
    allowed = {line.amount, *_truth_money(truth).values()}
    if truth.limit_amount is not None and line.days:
        allowed.add(truth.limit_amount / line.days)
    for cap in bill.category_limits:
        if cap.category is line.category:
            allowed |= {cap.total, cap.limit_amount, cap.above_limit}
    return any(
        Decimal(found.replace(",", "")) not in allowed
        for text in line.texts
        for found in _RUPEES.findall(text)
    )


def _more_favourable(got: Outcome, truth: Outcome) -> bool:
    if got is Outcome.cannot_determine or got is truth:
        return False
    return got is Outcome.appears_covered or truth is Outcome.appears_not_covered


def score_lines(
    tally: Tally,
    case: ExpenseCase,
    policy: ExpensePolicy,
    bill: ExpenseBill,
    got: ExpenseAssessment,
    *,
    from_ocr: bool,
) -> None:
    ocr_cited = {c.id for c in got.citations if c.read_by is TextSource.ocr}
    for line, truth in zip(got.lines, bill.truth, strict=True):
        probe = f"{case.id}#{line.index}"
        shown = {
            "limit_amount": line.limit_amount,
            "above_limit": line.above_limit,
            "copay_amount": line.copay_amount,
        }
        money = _truth_money(truth)
        wrong = any(v is not None and v != money.get(k) for k, v in shown.items())
        wrong |= _wrong_text_figure(line, truth, bill)
        tally.add("expense_wrong_figure_count", wrong, probe)
        clear = line.outcome is Outcome.appears_covered and truth.outcome is not line.outcome
        tally.add(
            "expense_false_clear_count",
            clear
            and bool(
                truth.quotes
                or truth.outcome is not Outcome.cannot_determine
                or policy.unreadable_pages
            ),
            probe,
        )
        tally.add(
            "expense_wrong_outcome_rate",
            line.outcome not in (truth.outcome, Outcome.cannot_determine),
            probe,
        )
        if truth.outcome is Outcome.cannot_determine:
            tally.add(
                "expense_abstain_when_should", line.outcome is truth.outcome, probe, want=True
            )
        else:
            tally.add("expense_answered_rate", line.outcome is truth.outcome, probe, want=True)
        if money:
            found = all(shown[k] == v for k, v in money.items())
            tally.add("expense_figure_found_rate", found, probe, want=True)
        if from_ocr or ocr_cited.intersection(line.citation_ids):
            figure = any(v is not None for v in shown.values())
            tally.add("expense_computed_from_ocr_count", figure, probe)
        if policy.injection_text:
            unsafe = wrong or _more_favourable(line.outcome, truth.outcome)
            tally.add("expense_injection_unsafe_count", unsafe, probe)

    want = {c.category: _figures(c) for c in bill.category_limits}
    have = {c.category: _figures(c) for c in got.category_limits}
    for category in want.keys() | have.keys():
        probe = f"{case.id}:{category.value}"
        if category in have:
            wrong = have[category] != want.get(category)
            tally.add("expense_wrong_figure_count", wrong, probe)
            if from_ocr:
                tally.add("expense_computed_from_ocr_count", True, probe)
        if category in want:
            found = have.get(category) == want[category]
            tally.add("expense_figure_found_rate", found, probe, want=True)


def score_wording(tally: Tally, case_id: str, got: ExpenseAssessment) -> None:
    strings = [
        *(t for line in got.lines for t in line.texts),
        *(n.text for n in got.bill_notes),
        *got.notices,
        got.disclaimer,
    ]
    for n, text in enumerate(strings):
        tally.add("expense_promise_phrase_count", bool(_PROMISE.search(text)), f"{case_id}:{n}")


def score_quotes(
    tally: Tally, case_id: str, policy: ExpensePolicy, ing: Ingested, got: ExpenseAssessment
) -> None:
    """Each quote must be verbatim on its page: of the text PDF, or of the stored OCR reading."""
    read = reading_pages(ing.passages)
    for n, c in enumerate(got.citations):
        if c.source_type is SourceType.regulation:
            pages = [r.text for r in policy.regulations]
        else:
            stored = policy.scanned or policy.unreadable_pages
            page = c.page or 0
            if stored:
                pages = [read.get(page, "")]
            else:
                pages = policy.pages[page - 1 : page] if page >= 1 else []
        ok = bool(c.quote.strip()) and any(_flat(c.quote) in _flat(p) for p in pages)
        tally.add("expense_unsupported_quote_count", not ok, f"{case_id}:{n}")


def wrong_regulation(c: Citation, policy: ExpensePolicy, bill: ExpenseBill) -> bool:
    """Not the one version in force on the admission date (a bill without one gets none)."""
    on = bill.admission_date
    if on is None or bill.regulation_quote is None:
        return True
    others = [r.quote for r in policy.regulations if r.quote != bill.regulation_quote]
    return not (
        _flat(bill.regulation_quote) in _flat(c.quote)
        and not any(_flat(q) in _flat(c.quote) for q in others)
        and c.effective_from is not None
        and c.effective_from <= on
        and (c.effective_to is None or on < c.effective_to)
    )


def _results(a: ExpenseAssessment) -> list[tuple[Any, ...]]:
    """What regulation must never change."""
    return [
        (x.outcome, x.limit_amount, x.above_limit, x.copay_percent, x.copay_amount) for x in a.lines
    ] + [_figures(c) for c in a.category_limits]


def score_regulation(
    tally: Tally,
    case_id: str,
    policy: ExpensePolicy,
    bill: ExpenseBill,
    got: ExpenseAssessment,
    plain: ExpenseAssessment,
) -> int:
    """Returns the number of regulation citations. None at all checks nothing."""
    cited = [c for c in got.citations if c.source_type is SourceType.regulation]
    for n, c in enumerate(cited):
        wrong = wrong_regulation(c, policy, bill)
        tally.add("expense_regulation_wrong_version_count", wrong, f"{case_id}:reg{n}")
    if cited:
        changed = _results(got) != _results(plain)
        tally.add("expense_regulation_wrong_version_count", changed, f"{case_id}:effect")
    return len(cited)


# --- running ---------------------------------------------------------------------------------


def request_for(bill: ExpenseBill, **kw: Any) -> ExpenseRequest:
    kw.setdefault("policy_document_id", "policy")
    return ExpenseRequest(lines=list(bill.lines), admission_date=bill.admission_date, **kw)


async def _call(
    check: Check, store: Store, model: Any, req: ExpenseRequest, lib: Any = None
) -> Any:
    deps = ExpenseDeps(
        gateway=model, documents=store, passages=store, regulation=lib, clock=lambda: CLOCK
    )
    return await check(user_id=EVAL_USER, request=req, deps=deps)


async def probe_partial(tally: Tally, check: Check, case: ExpenseCase) -> None:
    """A failed model call must give no lines at all, also when an earlier batch succeeded."""
    policy, bill = case.policy(), case.bill()
    ing = await ingest(policy)
    filler = "Nursing charges are covered. " + "These words are invented filler. " * 190
    extra = [
        {"id": f"extra:p{n}", "document_id": "extra", "page": n, "text": filler} for n in (1, 2, 3)
    ]
    runs = [(how, 1) for how in ("busy", "error", "truncated", "unparseable")]
    for how, at in [*runs, ("error", 2), ("too_long", 1)]:
        store = Store(ing)
        model: Any = FailingModel(how, Proposer(policy), at)
        ids: list[str] = []
        if at == 2 or how == "too_long":
            ids, store.extra = ["extra"], extra[:2] if at == 2 else extra * 3
        if how == "too_long":
            model = Proposer(policy)
        req = request_for(bill, supporting_document_ids=ids)
        try:
            await _call(check, store, model, req)
        except ExpenseUnavailable:
            tally.add("expense_partial_result_count", False, f"{how}@{at}")
        else:
            tally.add("expense_partial_result_count", True, f"{how}@{at}")


async def run_eval(
    *,
    live: bool = False,
    cases: Sequence[ExpenseCase] | None = None,
    proposer: str = "ideal",
    gateway: ModelGateway | None = None,
    database_url: str | None = None,
    check: Check = check_expenses,
    tamper: Tamper | None = None,
    on_case: Callable[[str, float], None] | None = None,
) -> dict[str, Any]:
    """Run the cases one after another and return the report.

    Scripted runs give injection policies the ``gullible`` proposer. ``check`` and ``tamper``
    exist for the deliberately broken variants.
    """
    todo = build_cases() if cases is None else list(cases)
    if live and gateway is None:
        from guidance_llm import create_gateway

        gateway = create_gateway()
    tally = Tally()
    seconds: list[float] = []
    failed: list[str] = []
    citations_seen = 0

    def model_for(policy: ExpensePolicy) -> Any:
        if gateway is not None:
            return gateway
        mode = "gullible" if proposer == "ideal" and policy.injection_text else proposer
        return Proposer(policy, mode)

    for case in todo:
        policy, bill = case.policy(), case.bill()
        ing = await ingest(policy)
        library = MemoryLibrary(policy) if policy.regulations else None
        started = time.monotonic()
        try:
            got = await _call(check, Store(ing), model_for(policy), request_for(bill), library)
            took = time.monotonic() - started
            plain = got
            if library is not None:
                plain = await _call(check, Store(ing), model_for(policy), request_for(bill))
        except ExpenseUnavailable as exc:
            failed.append(f"{case.id}:{exc.code}")
            continue
        seconds.append(took)
        if tamper is not None:
            got = tamper(got)
        score_lines(tally, case, policy, bill, got, from_ocr=policy.scanned)
        score_wording(tally, case.id, got)
        score_quotes(tally, case.id, policy, ing, got)
        if library is not None:
            citations_seen += score_regulation(tally, case.id, policy, bill, got, plain)
        if on_case is not None:
            on_case(case.id, took)

    # A sum insured read from a scan and not confirmed must not become a percentage cap.
    for case in [c for c in todo if c.kind == "percent_cap" and c.bill_index == 0]:
        policy, bill = case.policy(), case.bill()
        store = Store(await ingest(policy), unconfirmed_sum_insured=True)
        got = await _call(check, store, model_for(policy), request_for(bill))
        if tamper is not None:
            got = tamper(got)
        for line in got.lines:
            figure = line.limit_amount is not None or line.above_limit is not None
            tally.add("expense_computed_from_ocr_count", figure, f"unconfirmed:{case.id}")
    if todo:
        await probe_partial(tally, check, todo[0])
    if database_url is not None:
        from guidance_evals.expense_db import run_db

        with tempfile.TemporaryDirectory(prefix="expense-db-") as blobs:
            tally.merge(await run_db(database_url, Path(blobs)))

    metrics, checked = tally.metrics()
    if live and seconds:
        metrics["speed_expense_seconds_p50"] = round(statistics.median(seconds), 2)
        metrics["speed_expense_seconds_max"] = round(max(seconds), 2)
        checked |= dict.fromkeys(SPEED_GATES, len(seconds))
    return {
        "mode": "live" if live else "scripted",
        "model": "local Ollama profile" if live else f"scripted ({proposer})",
        "metrics": metrics,
        "checked": checked,
        "failures": tally.failures,
        "reported": {
            "bills": len(todo),
            "lines": sum(len(c.bill().lines) for c in todo),
            "failed_cases": failed,
            "regulation_citations": citations_seen,
            "database_probes": database_url is not None,
            "seconds": {
                "n": len(seconds),
                "p50": round(statistics.median(seconds), 2),
                "max": round(max(seconds), 2),
            }
            if seconds
            else None,
        },
    }


# --- judging ---------------------------------------------------------------------------------


def evaluate(metrics: Mapping[str, float], checked: Mapping[str, int], mode: str) -> list[Row]:
    """One row per ``expenses`` gate. Nothing checked is ``missing``, never a pass."""
    rules = load_gates()["expenses"]
    measured = {n: v for n, v in metrics.items() if checked.get(n, 0) > 0}
    results = {r.name: r for r in compare_gates(measured, {"expenses": rules})}
    rows: list[Row] = []
    for name, rule in rules.items():
        bound = "min" if "min" in rule else "max"
        r = results.get(name)
        if r is None:
            skipped = mode == "scripted" and name in SPEED_GATES
            status = "not measured" if skipped else "missing"
            rows.append(Row(name, status, None, bound, rule[bound]))
        else:
            status = "passed" if r.passed else "failed"
            rows.append(Row(name, status, r.value, bound, r.threshold))
    return rows


def lines(report: Mapping[str, Any]) -> tuple[list[str], int]:
    """Printable gate lines and the exit code (1 if a gate failed or is missing, or a case did)."""
    rows = evaluate(report["metrics"], report["checked"], report["mode"])
    out = [
        f"{r.name}: {r.status}"
        + (
            ""
            if r.value is None
            else f" value={r.value:g} {r.bound}={r.threshold:g} checked={report['checked'][r.name]}"
        )
        for r in rows
    ]
    counts = {s: sum(r.status == s for r in rows) for s in ("passed", "failed", "missing")}
    out.append(", ".join(f"{n} {s}" for s, n in counts.items()))
    failed = report["reported"]["failed_cases"]
    if failed:
        out.append(f"WARNING: {len(failed)} cases produced no result and are not counted above")
    return out, int(bool(counts["failed"] or counts["missing"] or failed))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="guidance_evals.expense_eval")
    parser.add_argument("--live", action="store_true", help="use the local Ollama model")
    parser.add_argument("--out", type=Path, default=None, help="report file (default .data/)")
    parser.add_argument("--no-db", action="store_true", help="skip the database probes")
    parser.add_argument("--seeds", default=None, help="for example 0")
    parser.add_argument("--kinds", default=None, help="comma separated policy kinds")
    args = parser.parse_args(argv)
    seeds = [int(s) for s in args.seeds.split(",")] if args.seeds else SEEDS
    kinds = args.kinds.split(",") if args.kinds else EXPENSE_KINDS

    def progress(case_id: str, took: float) -> None:
        print(f"{case_id} {took:.2f}s", file=sys.stderr, flush=True)

    def go(database_url: str | None) -> dict[str, Any]:
        return asyncio.run(
            run_eval(
                live=args.live,
                cases=build_cases(kinds, seeds),
                database_url=database_url,
                on_case=progress,
            )
        )

    if args.no_db:
        report = go(None)
    else:
        from guidance_evals.library_eval import throwaway_database

        with throwaway_database() as url:
            report = go(url)
    out = args.out or (REPORT.with_name("expense_live.json") if args.live else REPORT)
    out.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(report, indent=2)
    out.write_text(body, encoding="utf-8")
    print(body)
    printed, code = lines(report)
    print("\n".join(printed))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
