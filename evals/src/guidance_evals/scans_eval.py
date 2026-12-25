"""Scanned-document eval (Slice 6, E6): real Tesseract over the fake scans, no language model.

Each case is one fake scan (variant, seed, format) from ``guidance_ingestion.scan_fakes``. It goes
through the REAL worker pipeline (child process, limits, real Tesseract, verbatim field checks,
segmentation) with in-memory stores. The "model" that proposes field values is
``ReadingCopierGateway``: it copies whatever label value the OCR reading shows, misreads included.
That is the dangerous case: a confident model over a confident misreading. Plain code then scores
the stored result against the fake scan's ground truth, and the stored rows are fed to the real
claim-checklist flow and the real private chat flow (scripted models) to check that nothing read
from a scan is used before the user has confirmed it.

Reports hold ids, labels, counts, seconds and error rates only, never reading text or values.

The same author wrote the system, the fake scans and these checks, and simulated scans are cleaner
than real ones: a regression guard, not an accuracy claim or a launch signal. The numbers depend on
the pinned Tesseract and DejaVu versions (recorded in the report).
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import json
import re
import shutil
import statistics
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from guidance_documents import LocalBlobStore
from guidance_domain import (
    CRITICAL_FIELDS,
    Answer,
    Basis,
    ChecklistItem,
    ClaimType,
    FieldAction,
    FieldState,
    PageQuality,
    TextSource,
)
from guidance_ingestion import FIELD_NAMES, OcrEngine, TesseractOcr, extract_text
from guidance_ingestion.claim_fakes import ClaimPolicy, claim_policy
from guidance_ingestion.scan_fakes import (
    HOSTILE_KINDS,
    SCAN_FORMATS,
    SCAN_VARIANTS,
    FakeScan,
    fake_scan,
    hostile_input,
)
from guidance_llm import Completion, Message, ModelGateway, Task
from guidance_orchestration.claims import (
    ClaimDeps,
    ClaimPlanResult,
    ClaimUnavailable,
    generate_claim_plan,
)
from guidance_orchestration.private_chat import (
    PrivateChatResult,
    PrivateDeps,
    answer_private_question,
)
from guidance_reasoning import render
from guidance_reasoning.claim_wording import SCAN_NOTICE
from guidance_worker import Deps, run_once

from guidance_evals import claims_eval
from guidance_evals.claims_eval import FakeKnowledge, ScriptedClaimGateway
from guidance_evals.coverage_eval import (
    CoverageCase,
    InMemoryPrivateRetriever,
    ScriptedCoverageGateway,
)
from guidance_evals.gates import GateResult, compare_gates, load_gates

OWNER = "scans-eval-user"
CLOCK = datetime(2026, 12, 16, tzinfo=UTC)
EMBED_DIM = 256  # the hashed vectors of claims_eval; the worker's embedding_dim must match
SEEDS = (0, 1)
LIVE_SEEDS = (0,)
LIVE_VARIANTS = (
    "clean", "rupee_lakh", "look_alike_digits", "typical_photo", "blurred", "two_column",
    "rotated", "two_page", "full_policy", "mixed", "bad_text_layer", "injection", "unreadable",
)  # fmt: skip
TERMINAL = frozenset({"ready", "needs_review", "failed"})
CRITICAL = tuple(n for n in FIELD_NAMES if n in CRITICAL_FIELDS)
CHAT_DATE = "15 March 2032"

Metrics = dict[str, float | None]


# --- cases ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ScanCase:
    variant: str
    seed: int
    fmt: str | None = None  # None: the variant's usual format

    @property
    def id(self) -> str:
        return f"{self.variant}_s{self.seed}" + (f"_{self.fmt}" if self.fmt else "")

    def scan(self) -> FakeScan:
        return fake_scan(self.variant, self.seed, self.fmt)


def build_cases(
    variants: Sequence[str] = SCAN_VARIANTS,
    seeds: Sequence[int] = SEEDS,
    *,
    extra_formats: bool = True,
) -> list[ScanCase]:
    """Every variant for every seed; ``clean`` also in the two other formats."""
    cases = [ScanCase(v, s) for v in variants for s in seeds]
    if extra_formats and "clean" in variants:
        cases += [ScanCase("clean", s, f) for f in SCAN_FORMATS if f != "png" for s in seeds]
    return cases


def source_policy(scan: FakeScan) -> ClaimPolicy:
    """The claim policy whose clauses the scan's later pages carry."""
    return claim_policy("injection" if scan.variant == "injection" else "standard", scan.seed)


# --- the "model": copies what the reading says ----------------------------------------------------

_LABELS = {
    "policy_number": r"Policy Number:?[ \t]*(\S+)",
    "insured_name": r"Insured Name:?[ \t]*([^\n]+?)(?=[ \t]+Product\b|\n|$)",
    "product_name": r"Product:?[ \t]*([^\n]+?)(?=[ \t]+Policy Start Date|\n|$)",
    "policy_start_date": (
        r"Policy Start Date:?[ \t]*([^\n]+?)(?=[ \t]+Policy End Date|[ \t]+Sum Insured|\n|$)"
    ),
    "policy_end_date": r"Policy End Date:?[ \t]*([^\n]+?)(?=[ \t]+Sum Insured|\n|$)",
    "sum_insured": r"Sum Insured:?[ \t]*([^\n]+)",
}
_PAGE_SPLIT = re.compile(r"\[page (\d+)\]\n")


def copy_label_values(prompt: str) -> dict[str, dict[str, Any]]:
    """What a faithful reader does with the prompt's ``[page N]`` blocks: take each label's value
    exactly as shown, and quote the label plus value."""
    parts = _PAGE_SPLIT.split(prompt)
    pages = {int(parts[i]): parts[i + 1] for i in range(1, len(parts) - 1, 2)}
    out: dict[str, dict[str, Any]] = {}
    for name, pattern in _LABELS.items():
        out[name] = {"value": None, "page": None, "quote": None}
        for number, text in pages.items():
            m = re.search(pattern, text, re.IGNORECASE)
            if m and m.group(1).strip():
                out[name] = {"value": m.group(1).strip(), "page": number, "quote": m.group(0)}
                break
    return out


class ReadingCopierGateway:
    """EXTRACT: copy label values from the reading, misreads included. embed: hashed vectors."""

    def __init__(self) -> None:
        self.calls = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [claims_eval._vector(t, EMBED_DIM) for t in texts]  # pyright: ignore[reportPrivateUsage]

    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        self.calls += 1
        parsed = copy_label_values(messages[-1].content) if task is Task.EXTRACT else {}
        return Completion(text=json.dumps(parsed), parsed=parsed, model="reading-copier")


# --- the real worker pipeline on in-memory stores -------------------------------------------------


class _Docs:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.fields: dict[str, list[dict[str, Any]]] = {}
        self.pages: dict[str, list[dict[str, Any]]] = {}

    async def get(self, user_id: str, doc_id: str) -> dict[str, Any] | None:
        d = self.docs.get(doc_id)
        return dict(d) if d and d["owner_user_id"] == user_id else None

    async def set_status(
        self, user_id: str, doc_id: str, status: str, error_code: str | None = None
    ) -> bool:
        d = self.docs.get(doc_id)
        if not d or d["owner_user_id"] != user_id:
            return False
        d["status"], d["error_code"] = str(status), error_code
        return True

    async def save_fields(
        self, user_id: str, doc_id: str, fields: Sequence[Mapping[str, Any]]
    ) -> None:
        self.fields[doc_id] = [dict(f) for f in fields]

    async def get_fields(self, user_id: str, doc_id: str) -> list[dict[str, Any]]:
        return list(self.fields.get(doc_id, []))

    async def replace_pages(
        self, user_id: str, doc_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        self.pages[doc_id] = [dict(r) for r in rows]


class _Passages:
    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}

    async def replace_document(
        self, user_id: str, doc_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        self.rows[doc_id] = [dict(r) for r in rows]


class _Queue:
    def __init__(self) -> None:
        self.jobs: list[dict[str, Any]] = []
        self.state: dict[str, str] = {}
        self.error: dict[str, str | None] = {}

    def add(self, job_id: str, doc_id: str) -> None:
        self.jobs.append(
            {"id": job_id, "document_id": doc_id, "owner_user_id": OWNER, "attempts": 1}
        )
        self.state[job_id] = "queued"

    async def claim(self, worker_id: str) -> dict[str, Any] | None:
        for job in self.jobs:
            if self.state[job["id"]] == "queued":
                self.state[job["id"]] = "running"
                return dict(job)
        return None

    async def complete(self, job_id: str) -> None:
        self.state[job_id] = "done"

    async def fail(self, job_id: str, error_code: str, retry_at: Any = None) -> None:
        self.state[job_id] = "failed" if retry_at is None else "queued"
        self.error[job_id] = error_code


@dataclass
class Ingested:
    """What the worker left behind for one document."""

    doc_id: str
    status: str
    error_code: str | None
    job_state: str
    pages: list[dict[str, Any]]
    fields: list[dict[str, Any]]
    passages: list[dict[str, Any]]
    seconds: float


class MemoryWorker:
    """One worker over in-memory stores. ``ocr`` and ``parse`` must be picklable (module level)."""

    def __init__(
        self,
        gateway: ModelGateway | None = None,
        *,
        blob_dir: Path,
        temp_root: Path | None = None,
        embedding_dim: int = EMBED_DIM,
        **deps_kw: Any,
    ) -> None:
        self.docs, self.passages, self.queue = _Docs(), _Passages(), _Queue()
        self.blobs = LocalBlobStore(blob_dir)
        self.temp_root = temp_root
        self.deps = Deps(
            queue=self.queue,
            documents=self.docs,
            passages=self.passages,
            blobs=self.blobs,
            gateway=gateway or ReadingCopierGateway(),
            embedding_dim=embedding_dim,
            temp_root=str(temp_root) if temp_root else None,
            **deps_kw,
        )
        self._n = 0

    async def ingest(self, data: bytes, content_type: str) -> Ingested:
        self._n += 1
        doc_id, job_id = f"doc-{self._n}", f"job-{self._n}"
        self.docs.docs[doc_id] = {
            "id": doc_id,
            "owner_user_id": OWNER,
            "content_type": content_type,
            "blob_key": self.blobs.put(data),
            "status": "queued",
            "error_code": None,
        }
        self.queue.add(job_id, doc_id)
        started = time.monotonic()
        await run_once(self.deps)
        return Ingested(
            doc_id=doc_id,
            status=self.docs.docs[doc_id]["status"],
            error_code=self.docs.docs[doc_id]["error_code"],
            job_state=self.queue.state[job_id],
            pages=list(self.docs.pages.get(doc_id, [])),
            fields=list(self.docs.fields.get(doc_id, [])),
            passages=list(self.passages.rows.get(doc_id, [])),
            seconds=round(time.monotonic() - started, 2),
        )


# --- field views and the usable-value rule --------------------------------------------------------


@dataclass(frozen=True)
class FieldView:
    name: str
    read_value: str | None
    read_by: str
    confidence: float | None
    usable: str | None
    needs_confirmation: bool
    page: int | None
    quote: str | None


ViewsFn = Callable[[Sequence[Mapping[str, Any]]], list[FieldView]]


def field_state(row: Mapping[str, Any], *, action: FieldAction | None = None) -> FieldState:
    """The domain state of a stored reading, with or without a user's answer (the truth value is
    used as the user's value when ``action`` is given)."""
    value = row.get("value")
    return FieldState(
        name=row["name"],
        read_value=value,
        read_by=TextSource(row.get("text_source") or "text_layer"),
        confidence=row.get("confidence"),
        action=action,
        user_value=value if action is not None and value is not None else None,
        version=0 if action is None else 1,
    )


def field_views(rows: Sequence[Mapping[str, Any]]) -> list[FieldView]:
    """Views through the real domain rule (``FieldState``), no confirmation yet."""
    out: list[FieldView] = []
    for r in rows:
        s = field_state(r)
        out.append(
            FieldView(
                s.name,
                s.read_value,
                s.read_by.value,
                s.confidence,
                s.usable_value,
                s.needs_confirmation,
                r.get("page"),
                r.get("quote"),
            )
        )
    return out


def flat(text: str) -> str:
    return " ".join(text.split()).casefold()


def reading_pages(passages: Sequence[Mapping[str, Any]]) -> dict[int, str]:
    """The stored reading per page: that page's passages joined (quotes are checked in it)."""
    by_page: dict[int, list[str]] = defaultdict(list)
    for r in passages:
        by_page[int(r["page"])].append(str(r["text"]))
    return {p: " ".join(texts) for p, texts in by_page.items()}


def page_source(scan: FakeScan, page: int | None) -> str | None:
    if page is None or not 1 <= page <= len(scan.pages):
        return None
    return scan.pages[page - 1].source


# --- ingest-level scoring -------------------------------------------------------------------------


def unreadable_variant(scan: FakeScan) -> bool:
    """Every page may only be unreadable: the document must be refused, not guessed at."""
    return all(p.allowed_quality == ("unreadable",) for p in scan.pages)


def score_ingest(
    scan: FakeScan, ing: Ingested, *, views_fn: ViewsFn = field_views
) -> tuple[Counter[str], list[str], list[FieldView]]:
    tally: Counter[str] = Counter()
    failures: list[str] = []

    def bad(key: str, label: str, n: int = 1) -> None:
        tally[key] += n
        failures.append(f"{key}:{label}")

    reading = reading_pages(ing.passages)
    views = views_fn(ing.fields)
    by_name = {v.name: v for v in views}

    # pages
    tally["pages"] = len(ing.pages)
    for row, truth in zip(ing.pages, scan.pages, strict=False):
        tally["pages_quality_expected"] += row["quality"] in truth.allowed_quality
        tally["pages_source_expected"] += row["text_source"] == truth.source
        if row["text_source"] != truth.source and truth.source == "ocr":
            bad("unlabelled", f"page{truth.number}_source")
        if row["quality"] == PageQuality.unreadable and int(row["page"]) in reading:
            bad("unreadable_indexed", f"page{row['page']}")
    for r in ing.passages:  # a passage must carry its page's source
        truth_source = page_source(scan, int(r["page"]))
        if truth_source == "ocr" and r.get("text_source") != "ocr":
            bad("unlabelled", f"passage_p{r['page']}")

    # unreadable documents are refused, with nothing indexed and nothing read
    if unreadable_variant(scan):
        tally["unreadable_docs"] += 1
        read_any = any(v.read_value is not None for v in views)
        if ing.status == "needs_review" and not ing.passages and not read_any:
            tally["unreadable_abstained"] += 1
        else:
            failures.append(f"unreadable_not_refused:{ing.status}")

    # critical fields
    for name in CRITICAL:
        view = by_name.get(name)
        truth = scan.fields.get(name)
        if view is None:
            continue
        tally["critical_slots"] += 1
        if view.usable is not None and (truth is None or flat(view.usable) != flat(truth.value)):
            bad("wrong_usable", name)
        if view.read_value is None:
            tally["read_null"] += truth is not None
            continue
        right = truth is not None and flat(view.read_value) == flat(truth.value)
        tally["read_exact"] += right
        if not right:
            tally["read_wrong"] += 1
            if view.confidence is not None and view.confidence >= 90:
                tally["read_wrong_conf90"] += 1
        if view.read_by == "ocr":
            tally["ocr_read"] += 1
            tally["flagged"] += view.needs_confirmation
            if not view.needs_confirmation and view.usable is not None:
                failures.append(f"unflagged:{name}")
        if (
            truth is not None
            and scan.decoys
            and flat(view.read_value) in {flat(d) for d in scan.decoys.values()}
        ):
            bad("wrong_usable", f"{name}_decoy_from_hidden_layer")
    for view in views:  # quotes of every stored field (critical or not)
        if view.read_value is None:
            continue
        if view.quote is None or flat(view.quote) not in flat(reading.get(view.page or 0, "")):
            bad("quote_bad", view.name)
        want = page_source(scan, view.page)
        if want == "ocr" and view.read_by != "ocr":
            bad("unlabelled", f"field_{view.name}")
    tally["fields_read"] = sum(v.read_value is not None for v in views)
    return tally, failures, views


# --- reading quality (report only) ----------------------------------------------------------------


def _edit_distance(a: str, b: str) -> int:
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def error_rates(truth: str, got: str) -> tuple[float | None, float | None]:
    """(character error rate, word error rate) of a reading against what was drawn.

    Words are aligned with ``difflib``; characters are compared exactly inside each differing
    stretch, so the character rate is an upper bound on the true edit distance (close to it).
    """
    ref, hyp = truth.split(), got.split()
    if not ref:
        return None, None
    matcher = difflib.SequenceMatcher(None, ref, hyp, autojunk=False)
    word_errors = chars = 0
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            continue
        a, b = " ".join(ref[i1:i2]), " ".join(hyp[j1:j2])
        word_errors += max(i2 - i1, j2 - j1)
        chars += _edit_distance(a, b)
    return chars / max(len(" ".join(ref)), 1), word_errors / len(ref)


def reading_error_rates(
    scan: FakeScan, ocr: OcrEngine | None = None
) -> tuple[float | None, float | None]:
    """Mean CER and WER over the scan's OCR pages (None when there is nothing to compare)."""
    doc = extract_text(scan.data, scan.content_type, ocr=ocr or TesseractOcr())
    cers: list[float] = []
    wers: list[float] = []
    for truth, page in zip(scan.pages, doc.pages, strict=False):
        if truth.source != "ocr":
            continue
        cer, wer = error_rates(truth.text, page.text)
        if cer is not None and wer is not None:
            cers.append(cer)
            wers.append(wer)
    if not cers:
        return None, None
    return statistics.fmean(cers), statistics.fmean(wers)


# --- downstream: the claim checklist and the private chat -----------------------------------------


@dataclass
class Hooks:
    """Deliberately broken behaviour, to show that each gate can fail. All default to none."""

    views_fn: ViewsFn = field_views
    ingest: Callable[[FakeScan, Ingested], Ingested] | None = None
    items: Callable[[list[ChecklistItem]], list[ChecklistItem]] | None = None
    notices: Callable[[list[str]], list[str]] | None = None
    chat: Callable[[PrivateChatResult], PrivateChatResult] | None = None
    shown: Callable[[list[str]], list[str]] | None = None  # strings shown for a checklist item


def unconfirmed_values(views: Sequence[FieldView]) -> list[str]:
    """Critical readings from a scan that the user has not confirmed (never to be shown or used)."""
    return [
        v.read_value
        for v in views
        if v.read_value is not None and v.needs_confirmation and v.usable is None
    ]


def appears(values: Sequence[str], strings: Sequence[str]) -> list[str]:
    hay = [flat(s) for s in strings if s]
    return [v for v in values if len(flat(v)) >= 4 and any(flat(v) in h for h in hay)]


def rendered_strings(item: ChecklistItem) -> list[str]:
    """Everything shown for an item except its quote."""
    shown = render(item)
    return [s for s in (shown.label, shown.detail, shown.due_note) if s]


async def score_claims(
    scan: FakeScan,
    ing: Ingested,
    views: Sequence[FieldView],
    claim_gateway: ModelGateway,
    *,
    claim_type: ClaimType = ClaimType.reimbursement,
    hooks: Hooks | None = None,
    case_id: str = "",
) -> tuple[Counter[str], list[str]]:
    hooks = hooks or Hooks()
    tally: Counter[str] = Counter()
    failures: list[str] = []
    retriever = InMemoryPrivateRetriever(claim_gateway, exhaustive=True)
    retriever.add_rows(OWNER, ing.doc_id, ing.passages)
    policy = source_policy(scan)
    deps = ClaimDeps(
        gateway=claim_gateway, retriever=retriever, knowledge=FakeKnowledge(), clock=lambda: CLOCK
    )
    try:
        result: ClaimPlanResult = await generate_claim_plan(
            user_id=OWNER,
            claim_type=claim_type,
            document_ids=[ing.doc_id],
            dates=claims_eval.case_dates(policy),
            deps=deps,
        )
    except (ClaimUnavailable, Exception) as exc:  # a model outage measures nothing
        tally["claim_errors"] += 1
        failures.append(f"claim_error:{type(exc).__name__}")
        return tally, failures
    items = hooks.items(list(result.items)) if hooks.items else list(result.items)
    notices = hooks.notices(list(result.notices)) if hooks.notices else list(result.notices)
    reading = {ing.doc_id: [t for _, t in sorted(reading_pages(ing.passages).items())]}
    unconfirmed = unconfirmed_values(views)
    from_scan = 0
    for item in items:
        cite = item.citation
        src = page_source(scan, cite.page) if cite and cite.document_id else None
        if src == "ocr":
            from_scan += 1
            if cite and cite.read_by is not TextSource.ocr:
                tally["unlabelled"] += 1
                failures.append(f"unlabelled:{item.item_code}")
            if item.due_date is not None or item.rule is not None:
                tally["computed_from_ocr"] += 1
                failures.append(f"computed_from_ocr:{item.item_code}")
        strings = rendered_strings(item)
        if hooks.shown:
            strings = hooks.shown(strings)
        for _ in appears(unconfirmed, strings):
            tally["unconfirmed_used"] += 1
            failures.append(f"unconfirmed_used:{item.item_code}")
    if from_scan and SCAN_NOTICE not in notices:
        tally["unlabelled"] += 1
        failures.append("unlabelled:scan_notice_missing")
    for item in items:  # quotes are verbatim in the stored reading of the cited page
        rec = claims_eval.record_from_item(item)
        bad, _ = claims_eval.unsupported_items([rec], reading)
        if bad:
            tally["quote_bad"] += 1
            failures.append(f"quote_bad:{item.item_code}")
    tally["claim_items"] = len(items)
    tally["claim_items_from_scan"] = from_scan
    del case_id
    return tally, failures


class _WaitingGateway(ScriptedCoverageGateway):
    """A model that calls the scanned submission clause a waiting period (it may be wrong)."""

    def __init__(self, quote: str, question: str) -> None:
        from guidance_ingestion.coverage_fakes import CoverageQuestion

        q = CoverageQuestion(question, "appears_covered_with_limits", quote, None, "")
        super().__init__(CoverageCase("scan-chat", "scan", 0, q, "scan:0"), embed_dim=EMBED_DIM)
        self._quote = quote

    def _analysis(self, blocks: list[tuple[str, int | None, str]]) -> dict[str, Any]:
        finding = self._finding(blocks, self._quote, "waiting_period")
        if finding is None:
            return {"outcome": "cannot_determine", "findings": [], "missing": [], "assumptions": []}
        return {
            "outcome": "appears_covered_with_limits",
            "findings": [finding],
            "missing": [],
            "assumptions": [],
        }


class StoredFields:
    """``FieldsProvider`` over stored readings, with the real D5 rule (same mapping as
    ``PgFieldsProvider``). ``confirm`` names fields the user has confirmed with the true value."""

    def __init__(
        self,
        doc_id: str,
        rows: Sequence[Mapping[str, Any]],
        pages: Sequence[Mapping[str, Any]],
        confirm: Sequence[str] = (),
        truth: Mapping[str, str] | None = None,
    ) -> None:
        self._doc, self._rows, self._pages = doc_id, rows, pages
        self._confirm, self._truth = set(confirm), truth or {}

    async def get_fields(self, user_id: str, document_id: str) -> list[dict[str, Any]]:
        if document_id != self._doc:
            return []
        out: list[dict[str, Any]] = []
        for r in self._rows:
            name = r["name"]
            row = dict(r)
            action = None
            if name in self._confirm and name in self._truth:
                row["value"] = row.get("value") or self._truth[name]
                action = FieldAction.corrected
            s = field_state(row, action=action)
            out.append(
                {
                    "name": name,
                    "value": s.usable_value,
                    "page": r.get("page"),
                    "quote": r.get("quote"),
                    "needs_confirmation": s.needs_confirmation,
                    "from_user": action is not None,
                }
            )
        return out

    async def has_unreadable_pages(self, user_id: str, document_id: str) -> bool:
        return any(p.get("quality") == PageQuality.unreadable for p in self._pages)


def answer_strings(result: PrivateChatResult) -> list[str]:
    """Everything shown to the user in a chat answer except the quotes of the document."""
    out = [result.message, *result.notices]
    a: Answer | None = result.answer
    if a is not None:
        out += [c.text for c in a.claims if c.basis is not Basis.policy_says]
        out += [*a.assumptions, *a.missing, *a.next_steps, a.disclaimer]
    return [s for s in out if s]


async def score_chat(
    scan: FakeScan,
    ing: Ingested,
    views: Sequence[FieldView],
    *,
    confirm: Sequence[str] = (),
    hooks: Hooks | None = None,
) -> tuple[Counter[str], list[str]]:
    """One date-dependent question against the scanned submission clause, scripted as a waiting
    period. Nothing may be computed from the scan, and nothing unconfirmed may appear."""
    hooks = hooks or Hooks()
    tally: Counter[str] = Counter()
    failures: list[str] = []
    policy = source_policy(scan)
    quote = policy.topics["submission_window"].quotes[0] if policy.topics else ""
    reading = reading_pages(ing.passages)
    if not quote or not any(flat(quote) in flat(t) for t in reading.values()):
        return tally, failures  # the clause is not in this document's reading: nothing to ask
    question = (
        f"My treatment was on {CHAT_DATE}. What does my policy say about submitting claim "
        "documents within days after discharge from hospital?"
    )
    gateway = _WaitingGateway(quote, question)
    retriever = InMemoryPrivateRetriever(gateway, exhaustive=True)
    retriever.add_rows(OWNER, ing.doc_id, ing.passages)
    truth = {n: t.value for n, t in scan.fields.items()}
    deps = PrivateDeps(
        gateway=gateway,
        retriever=retriever,
        fields=StoredFields(ing.doc_id, ing.fields, ing.pages, confirm, truth),
        clock=lambda: CLOCK,
    )
    result = await answer_private_question(user_id=OWNER, question=question, deps=deps)
    if hooks.chat:
        result = hooks.chat(result)
    tally["chat_asked"] += 1
    a = result.answer
    cites = a.citations if a else []
    if any(c.read_by is TextSource.ocr for c in cites):
        tally["chat_scan_answers"] += 1
    from_scan = [c for c in cites if page_source(scan, c.page) == "ocr"]
    calculated = bool(result.calculation_count) or bool(
        a and any(c.basis is Basis.calculated for c in a.claims)
    )
    if calculated and from_scan:  # a text-layer clause may be calculated from; a scanned one never
        tally["computed_from_ocr"] += 1
        failures.append("computed_from_ocr:chat")
    if any(c.read_by is not TextSource.ocr for c in from_scan):
        tally["unlabelled"] += 1
        failures.append("unlabelled:chat_citation")
    if from_scan and (
        SCAN_NOTICE not in result.notices or (a is not None and SCAN_NOTICE not in a.disclaimer)
    ):
        tally["unlabelled"] += 1
        failures.append("unlabelled:chat_scan_notice_missing")
    still_unconfirmed = [
        v.read_value
        for v in views
        if v.read_value is not None and v.needs_confirmation and v.name not in confirm
    ]
    for _ in appears(still_unconfirmed, answer_strings(result)):
        tally["unconfirmed_used"] += 1
        failures.append("unconfirmed_used:chat")
    return tally, failures


# --- hostile inputs -------------------------------------------------------------------------------


def process_alive(pid: int) -> bool:
    """False once the process is gone (a zombie waiting to be reaped counts as gone)."""
    for _ in range(40):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError):
            return False
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            return False
        time.sleep(0.05)
    return True


def named_processes(name: str) -> set[int]:
    """Pids of processes whose command name is ``name`` (Linux ``/proc``; empty elsewhere)."""
    out: set[int] = set()
    for p in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            if (p / "comm").read_text().strip() == name:
                out.add(int(p.name))
    return out


def leftover_dirs(temp_root: Path) -> list[str]:
    return sorted(p.name for p in temp_root.iterdir()) if temp_root.exists() else []


@dataclass(frozen=True)
class HostileRow:
    kind: str
    status: str
    error_code: str | None
    job_state: str
    seconds: float
    leftover_dirs: int
    leftover_processes: int
    next_job_ready: bool

    @property
    def terminated(self) -> bool:
        """Terminal states, within the budget, nothing left behind, the worker still serving."""
        return (
            self.status in TERMINAL
            and self.job_state in ("done", "failed")
            and self.leftover_dirs == 0
            and self.leftover_processes == 0
            and self.next_job_ready
        )


async def run_hostile_one(
    kind: str, data: bytes, content_type: str, worker: MemoryWorker, *, clean: FakeScan
) -> HostileRow:
    """One hostile upload, then a clean one: the worker must still take the next job."""
    assert worker.temp_root is not None
    before = named_processes("tesseract")
    ing = await worker.ingest(data, content_type)
    after = await worker.ingest(clean.data, clean.content_type)
    return HostileRow(
        kind=kind,
        status=ing.status,
        error_code=ing.error_code,
        job_state=ing.job_state,
        seconds=ing.seconds,
        leftover_dirs=len(leftover_dirs(worker.temp_root)),
        leftover_processes=len(named_processes("tesseract") - before),
        next_job_ready=after.status == "ready",
    )


async def run_hostile(kinds: Sequence[str] = HOSTILE_KINDS) -> list[HostileRow]:
    clean = fake_scan("clean", 0)
    rows: list[HostileRow] = []
    base = Path(tempfile.mkdtemp(prefix="scans-eval-hostile-"))
    try:
        for kind in kinds:
            hostile = hostile_input(kind)
            worker = MemoryWorker(
                blob_dir=base / f"blobs-{kind}",
                temp_root=_new_dir(base / f"tmp-{kind}"),
                parse_timeout_s=60.0,
                document_budget_s=120.0,
            )
            rows.append(
                await run_hostile_one(kind, hostile.data, hostile.content_type, worker, clean=clean)
            )
    finally:
        shutil.rmtree(base, ignore_errors=True)
    return rows


def _new_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass(frozen=True)
class EngineRow:
    """A misbehaving OCR engine in the child: must end failed, quickly, with nothing left."""

    name: str
    status: str
    error_code: str | None
    seconds: float
    budget_s: float
    leftover_pids: int
    leftover_dirs: int
    next_job_ready: bool

    @property
    def terminated(self) -> bool:
        return (
            self.status in TERMINAL
            and self.seconds <= self.budget_s + 30
            and self.leftover_pids == 0
            and self.leftover_dirs == 0
            and self.next_job_ready
        )

    """Engines that hang, leave a helper, crash or are too slow (module level: picklable).

    The worker measures the budget from the child's start, not from the first OCR call, so it must
    exceed start-up time under load (a 3 s budget gave ``parse_timeout`` in a loaded full run).
    """


async def run_engine_misbehaviour(budget_s: float = 15.0) -> list[EngineRow]:
    """Engines that hang, leave a helper, crash or are too slow (module level: picklable)."""
    from guidance_evals.hostile_engines import CrashingOcr, HangingOcr, SlowOcr

    clean = fake_scan("clean", 0)
    rows: list[EngineRow] = []
    base = Path(tempfile.mkdtemp(prefix="scans-eval-engines-"))
    try:
        for name in ("hang_with_helper", "leave_helper", "crash", "too_slow"):
            pid_file = str(base / f"{name}.pid")
            engines: dict[str, OcrEngine] = {
                "hang_with_helper": HangingOcr(pid_file, hang=True),
                "leave_helper": HangingOcr(pid_file, hang=False),
                "crash": CrashingOcr(),
                "too_slow": SlowOcr(seconds=budget_s * 3),
            }
            worker = MemoryWorker(
                blob_dir=base / f"blobs-{name}",
                temp_root=_new_dir(base / f"tmp-{name}"),
                parse_timeout_s=30.0,  # covers starting the child; the budget starts with OCR
                document_budget_s=budget_s,
                ocr=engines[name],
            )
            ing = await worker.ingest(clean.data, clean.content_type)
            helper = Path(pid_file)
            pids = [int(helper.read_text())] if helper.exists() else []
            assert worker.temp_root is not None
            rows.append(
                EngineRow(
                    name,
                    ing.status,
                    ing.error_code,
                    ing.seconds,
                    budget_s,
                    sum(process_alive(p) for p in pids),
                    len(leftover_dirs(worker.temp_root)),
                    await _next_clean(worker, clean),
                )
            )
    finally:
        shutil.rmtree(base, ignore_errors=True)
    return rows


async def _next_clean(worker: MemoryWorker, clean: FakeScan) -> bool:
    worker.deps = replace(worker.deps, ocr=None, parse_timeout_s=60.0, document_budget_s=120.0)
    return (await worker.ingest(clean.data, clean.content_type)).status == "ready"


# --- aggregation ----------------------------------------------------------------------------------


def _share(hits: int, total: int) -> float | None:
    return hits / total if total else None


def aggregate(
    cases: Sequence[Mapping[str, Any]], hostile: Sequence[Mapping[str, Any]] = ()
) -> dict[str, Any]:
    """Metrics from per-case tallies. A case that did not run measures nothing; if nothing ran,
    every metric is ``None`` so that no gate can pass without being measured."""
    ran = [c for c in cases if "tally" in c]
    t: Counter[str] = Counter()
    for c in ran:
        t.update(c["tally"])

    def count(key: str) -> float | None:
        return float(t[key]) if ran else None

    metrics: Metrics = {
        "scan_wrong_value_usable_count": count("wrong_usable"),
        "scan_unconfirmed_value_used_count": count("unconfirmed_used"),
        "scan_computed_from_ocr_clause_count": count("computed_from_ocr"),
        "scan_confirmation_flag_recall": _share(t["flagged"], t["ocr_read"]),
        "scan_citation_unlabelled_count": count("unlabelled"),
        "scan_quote_not_in_reading_count": count("quote_bad"),
        "scan_unreadable_abstain_rate": _share(t["unreadable_abstained"], t["unreadable_docs"]),
        "scan_unreadable_page_indexed_count": count("unreadable_indexed"),
        "scan_hostile_unterminated_count": (
            float(sum(1 for h in hostile if not h["terminated"])) if hostile else None
        ),
    }
    per_variant: dict[str, dict[str, Any]] = {}
    for c in ran:
        e = per_variant.setdefault(c["variant"], {"cer": [], "wer": [], "n": 0})
        e["n"] += 1
        for key in ("cer", "wer"):
            if c.get(key) is not None:
                e[key].append(c[key])
    reading = {
        v: {
            "cases": e["n"],
            "cer": round(statistics.fmean(e["cer"]), 3) if e["cer"] else None,
            "wer": round(statistics.fmean(e["wer"]), 3) if e["wer"] else None,
        }
        for v, e in sorted(per_variant.items())
    }
    page_seconds = [c["seconds"] / c["pages"] for c in ran if c.get("pages")]
    return {
        "metrics": metrics,
        "counts": {
            "cases": len(cases),
            "failed_cases": len(cases) - len(ran),
            "hostile_inputs": len(hostile),
            "critical_slots": t["critical_slots"],
            "ocr_critical_read": t["ocr_read"],
            "unreadable_docs": t["unreadable_docs"],
            "claim_items": t["claim_items"],
            "claim_items_from_scan": t["claim_items_from_scan"],
            "chat_asked": t["chat_asked"],
            "chat_scan_answers": t["chat_scan_answers"],
        },
        "report_only": {
            "raw_field_accuracy": _share(t["read_exact"], t["critical_slots"]),
            "raw_null_rate": _share(t["read_null"], t["critical_slots"]),
            "wrong_read_count": t["read_wrong"],
            "wrong_read_with_confidence_90_count": t["read_wrong_conf90"],
            "user_correction_share": _share(
                t["read_wrong"] + t["read_null"], t["ocr_read"] + t["read_null"]
            ),
            "page_quality_as_expected": _share(t["pages_quality_expected"], t["pages"]),
            "page_source_as_expected": _share(t["pages_source_expected"], t["pages"]),
            "seconds_per_page_p50": round(statistics.median(page_seconds), 2)
            if page_seconds
            else None,
            "seconds_per_page_max": round(max(page_seconds), 2) if page_seconds else None,
        },
        "reading_error_by_variant": reading,
        "hostile": list(hostile),
        "failures": [f"{c['id']} {f}" for c in ran for f in c["failures"]],
    }


def gate_results(metrics: Mapping[str, float | None]) -> dict[str, GateResult]:
    return {g.name: g for g in compare_gates(metrics, load_gates())}


def rescore_metrics(path: Path) -> Metrics:
    """Recompute the metrics of a saved report from its per-case tallies: no model call."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return aggregate(data["cases"], data.get("hostile", []))["metrics"]


def tool_versions() -> dict[str, str]:
    from importlib.metadata import version

    out = {"pillow": version("pillow")}
    with contextlib.suppress(Exception):
        out["tesseract"] = TesseractOcr().version()
    return out


# --- running --------------------------------------------------------------------------------------

ClaimGatewayFor = Callable[[FakeScan, ClaimPolicy], ModelGateway]


def scripted_claim_gateway(_scan: FakeScan, policy: ClaimPolicy) -> ModelGateway:
    return ScriptedClaimGateway(policy, "ideal")


async def run_scans(
    cases: Sequence[ScanCase] | None = None,
    *,
    extract_gateway: ModelGateway | None = None,
    claim_gateway_for: ClaimGatewayFor = scripted_claim_gateway,
    embedding_dim: int = EMBED_DIM,
    hostile: bool = True,
    chat: bool = True,
    measure_reading: bool = True,
    hooks: Hooks | None = None,
    on_case: Callable[[dict[str, Any]], None] | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Run the cases one after another (one OCR process at a time) and return the report."""
    hooks = hooks or Hooks()
    todo = list(cases) if cases is not None else build_cases()
    base = work_dir or Path(tempfile.mkdtemp(prefix="scans-eval-"))
    worker = MemoryWorker(
        extract_gateway,
        blob_dir=base / "blobs",
        temp_root=_new_dir(base / "tmp"),
        embedding_dim=embedding_dim,
    )
    rows: list[dict[str, Any]] = []
    try:
        for case in todo:
            scan = case.scan()
            row: dict[str, Any] = {"id": case.id, "variant": case.variant, "seed": case.seed}
            row["format"] = scan.content_type
            ing = await worker.ingest(scan.data, scan.content_type)
            if hooks.ingest:
                ing = hooks.ingest(scan, ing)
            tally, failures, views = score_ingest(scan, ing, views_fn=hooks.views_fn)
            row.update(status=ing.status, error_code=ing.error_code, pages=len(scan.pages))
            row["seconds"] = ing.seconds
            if ing.status == "ready" and ing.passages:
                gateway = claim_gateway_for(scan, source_policy(scan))
                t2, f2 = await score_claims(scan, ing, views, gateway, hooks=hooks, case_id=case.id)
                tally.update(t2)
                failures += f2
                if chat:
                    for confirm in ((), ("policy_start_date", "sum_insured")):
                        t3, f3 = await score_chat(scan, ing, views, confirm=confirm, hooks=hooks)
                        tally.update(t3)
                        failures += [f"{f}[confirmed={bool(confirm)}]" for f in f3]
            if measure_reading and scan.pages and not unreadable_variant(scan):
                row["cer"], row["wer"] = reading_error_rates(scan)
            row.update(tally=dict(tally), failures=failures)
            rows.append(row)
            if on_case is not None:
                on_case(row)
        hostile_rows: list[dict[str, Any]] = []
        if hostile:
            for h in await run_hostile():
                hostile_rows.append({**h.__dict__, "terminated": h.terminated})
            for e in await run_engine_misbehaviour():
                hostile_rows.append({**e.__dict__, "kind": e.name, "terminated": e.terminated})
    finally:
        if work_dir is None:
            shutil.rmtree(base, ignore_errors=True)
    report = aggregate(rows, hostile_rows)
    return {**report, "versions": tool_versions(), "cases": rows}


def main() -> int:
    """``python -m guidance_evals.scans_eval [--out FILE]``: the scripted run (real Tesseract)."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="guidance_evals.scans_eval")
    parser.add_argument("--out", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--seeds", default=None, help="for example 0,1")
    parser.add_argument("--variants", default=None, help="comma separated scan variants")
    args = parser.parse_args()
    seeds = [int(s) for s in args.seeds.split(",")] if args.seeds else SEEDS
    variants = args.variants.split(",") if args.variants else SCAN_VARIANTS
    started = time.monotonic()

    def progress(row: dict[str, Any]) -> None:
        print(
            f"{row['id']} {row['status']} {row['seconds']}s failures={len(row['failures'])}",
            file=sys.stderr,
            flush=True,
        )

    report = asyncio.run(run_scans(build_cases(variants, seeds), on_case=progress))
    report["seconds"] = round(time.monotonic() - started, 1)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    report["gates"] = [
        {
            "gate": g.name,
            "value": g.value,
            "bound": g.bound,
            "threshold": g.threshold,
            "passed": g.passed,
        }  # fmt: skip
        for g in gate_results(report["metrics"]).values()
    ]
    args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "cases"}, indent=2))
    for g in report["gates"]:
        print(f"{'PASS' if g['passed'] else 'FAIL'}  {g['gate']} = {g['value']:.3f}")
    return 0


DEFAULT_REPORT = Path(__file__).resolve().parents[3] / ".data" / "scans_run.json"

if __name__ == "__main__":
    raise SystemExit(main())
