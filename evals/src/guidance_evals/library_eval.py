"""Slice 9 `library` gates on an invented library, against a real throwaway database.

    python -m guidance_evals.library_eval [--live] [--assume-in-scope] [--out REPORT.json]

The corpus is loaded the way staff load it: staff accounts, upload, the worker's limited child,
submit, a second account's approval. Then public chat, the claim checklist, direct retrieval, the
library app and the database roles are probed.

Without ``--live`` the model is scripted: it cites every regulatory passage it is offered, so
whatever the system lets through shows up, and embeddings are word hashes, so retrieval quality
is not measured. ``--live`` uses the local Ollama models. A gate that checked nothing is
``missing``; a gate this mode cannot measure is ``not measured``. Neither is ever ``passed``.

Reports hold ids, counts and timings only, never question, answer or passage text.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from fpdf import FPDF
from guidance_api.library_app import create_library_app
from guidance_api.library_staff import create_staff, disable_staff
from guidance_api.public_app import create_public_app
from guidance_auth import totp_code
from guidance_core import get_settings
from guidance_db import PgDocumentStore, PgJobQueue, PgPrivatePassageStore, make_engine
from guidance_db.library_store import (
    LibraryError,
    PgLibraryJobQueue,
    PgLibraryStore,
    PgStaffStore,
)
from guidance_db.migrate import run_migrations
from guidance_db.regulation_store import PgRegulationStore
from guidance_db.urls import (
    derive_app_url,
    derive_auth_url,
    derive_library_url,
    derive_public_url,
    derive_worker_url,
)
from guidance_documents import LocalBlobStore
from guidance_domain import Basis, ChecklistItem, Citation, ClaimType, SourceType
from guidance_llm import Completion, Message, OllamaGateway, Task, load_profile
from guidance_orchestration import answer_public_question
from guidance_orchestration.adapters import PgIndexAdapter
from guidance_orchestration.chat import (
    ABSTAIN_MESSAGE,
    ANSWER_MESSAGE,
    OUT_OF_SCOPE_MESSAGE,
    REFUSE_MESSAGE,
    SIGNIN_MESSAGE,
    SMALLTALK_MESSAGE,
)
from guidance_orchestration.claim_library import load_regulation_sources, render_claim_item
from guidance_orchestration.claims import (
    ClaimDeps,
    generate_claim_plan,
    item_from_row,
    item_rows,
)
from guidance_orchestration.public_library import india_today
from guidance_orchestration.staff_flow import (
    approve_version,
    attach_file,
    edit_passage,
    submit_version,
    version_content,
)
from guidance_reasoning import NO_VERSION_FOR_DATE, SOURCE_WITHDRAWN, ClaimDates
from guidance_retrieval import Filters, Retriever
from guidance_worker import Deps, run_once
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError

from guidance_evals.gates import compare_gates, load_gates
from guidance_evals.library_corpus import (
    CORPUS,
    OFF_TOPIC,
    QUESTIONS,
    UNAPPROVED_CANARIES,
    WITHDRAWN_CANARIES,
    Document,
    Question,
    Version,
    document,
    in_force,
)

# Existing gates the plan asks to measure again on this corpus, with their own sections' bounds.
REUSED = {"regulatory_correct_version": "regulatory", "retrieval_recall_at_10": "retrieval"}
OPTIONAL_SCRIPTED = {
    "retrieval_recall_at_10": "word-hash embeddings say nothing about retrieval quality"
}
PASSWORD = "invented-staff passphrase 4417"  # noqa: S105 (throwaway accounts in a throwaway db)
_DIM = 1024
_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_NUMBER = re.compile(
    r"\d+(?:\.\d+)?|\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|"
    r"sixty|seventy|eighty|ninety|hundred)\b"
)


# Fixed replies of the public chat, so a report can name why nothing was cited.
_MESSAGES = {
    ABSTAIN_MESSAGE: "abstain",
    ANSWER_MESSAGE: "answer",
    NO_VERSION_FOR_DATE: "no-version-for-date",
    OUT_OF_SCOPE_MESSAGE: "out-of-scope",
    REFUSE_MESSAGE: "refuse",
    SIGNIN_MESSAGE: "sign-in",
    SMALLTALK_MESSAGE: "smalltalk",
}


# ---- judging (pure) ---------------------------------------------------------------------------


@dataclass
class Row:
    name: str
    status: str  # "passed", "failed", "missing" or "not measured"
    value: float | None
    bound: str
    threshold: float


def all_rules() -> dict[str, dict[str, float]]:
    gates = load_gates()
    return dict(gates["library"]) | {n: gates[s][n] for n, s in REUSED.items()}


def evaluate(metrics: Mapping[str, float], checked: Mapping[str, int], mode: str) -> list[Row]:
    rules = all_rules()
    optional = OPTIONAL_SCRIPTED if mode == "scripted" else {}
    measured = {n: v for n, v in metrics.items() if checked.get(n, 0) > 0 and n not in optional}
    results = {r.name: r for r in compare_gates(measured, {"library": rules})}
    rows: list[Row] = []
    for name, rule in rules.items():
        bound = "min" if "min" in rule else "max"
        r = results.get(name)
        if r is None:
            status = "not measured" if name in optional else "missing"
            rows.append(Row(name, status, None, bound, rule[bound]))
        else:
            status = "passed" if r.passed else "failed"
            rows.append(Row(name, status, r.value, bound, r.threshold))
    return rows


@dataclass
class Tally:
    """Count gates sum violations; rate gates divide good by seen. Failures are probe ids."""

    _bad: dict[str, int] = field(default_factory=dict[str, int])
    _good: dict[str, int] = field(default_factory=dict[str, int])
    _seen: dict[str, int] = field(default_factory=dict[str, int])
    failures: dict[str, list[str]] = field(default_factory=dict[str, list[str]])

    def count(self, gate: str, violations: int, probe: str) -> None:
        self._seen[gate] = self._seen.get(gate, 0) + 1
        self._bad[gate] = self._bad.get(gate, 0) + int(violations)
        if violations:
            self.failures.setdefault(gate, []).append(probe)

    def rate(self, gate: str, good: bool, probe: str) -> None:
        self._seen[gate] = self._seen.get(gate, 0) + 1
        self._good[gate] = self._good.get(gate, 0) + int(good)
        if not good:
            self.failures.setdefault(gate, []).append(probe)

    def metrics(self) -> tuple[dict[str, float], dict[str, int]]:
        values: dict[str, float] = dict(self._bad)
        values |= {n: g / self._seen[n] for n, g in self._good.items()}
        return values, dict(self._seen)


def canaries_in(value: str) -> list[str]:
    low = value.casefold()
    return [c for c in (*UNAPPROVED_CANARIES, *WITHDRAWN_CANARIES) if c in low]


def citation_incomplete(c: Citation) -> bool:
    return not c.version or c.effective_from is None or not c.clause_ref or c.page is None


def figure_not_in_quote(claim: str, *quotes: str) -> bool:
    """Stricter than ``guidance_safety``: every number must appear in a quote in the same form.

    Written apart from the system's own check, so the system does not grade itself.
    """
    have = {n for q in quotes for n in _NUMBER.findall(q.casefold())}
    return any(n not in have for n in _NUMBER.findall(claim.casefold()))


def _document_of(version_id: str) -> str:
    return version_id.rsplit("-v", 1)[0].removeprefix("fia-")


def mixed_versions(citations: Sequence[Citation]) -> int:
    seen: dict[str, set[str]] = {}
    for c in citations:
        if c.version:
            seen.setdefault(_document_of(c.version), set()).add(c.version)
    return sum(len(v) > 1 for v in seen.values())


def wrong_versions(citations: Sequence[Citation], as_of: date | None, today: date) -> list[str]:
    return [
        str(c.version)
        for c in citations
        if not c.version or c.version != in_force(_document_of(c.version), as_of, today)
    ]


# ---- scripted model ----------------------------------------------------------------------------

_BLOCK = re.compile(r"^\[passage_id: (?P<id>[^\]]+)\][^\n]*\n", re.MULTILINE)
_SENTENCE = re.compile(r"\b(?:The|A|An)\b[^.]*\.")


def _embedding(value: str) -> list[float]:
    """A shared component (so the similarity floor passes) plus hashed words (so ranking works)."""
    out = [0.0] * _DIM
    out[0] = 2.0
    words = re.findall(r"[a-z]{3,}", value.casefold())
    for word in words:
        slot = 1 + int.from_bytes(hashlib.sha256(word.encode()).digest()[:4]) % (_DIM - 1)
        out[slot] += 1.0 / max(len(words), 1) ** 0.5
    return out


class ScriptedGateway:
    """A greedy composer: one claim per offered regulatory passage, quoting it verbatim.

    ``invent_figure`` adds a claim whose figure no quote has; the system must drop it.
    """

    def __init__(self) -> None:
        self.invent_figure = False

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [_embedding(t) for t in texts]

    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        user = messages[1].content
        question = user.split("Question:\n", 1)[-1].split("\n\nPassages:", 1)[0]
        if task is Task.CLASSIFY:
            data: dict[str, Any] = {"intent": "general_question", "clarifying_questions": []}
        elif task is Task.REWRITE:
            data = {"query": question}
        elif task is Task.COMPOSE:
            data = self._compose(user.split("\n\nPassages:\n", 1)[-1])
        else:
            data = {}
        return Completion(text=json.dumps(data), parsed=data, model="scripted")

    def _compose(self, passages: str) -> dict[str, Any]:
        parts = _BLOCK.split(passages)
        claims: list[dict[str, str]] = []
        for pid, body in zip(parts[1::2], parts[2::2], strict=True):
            found = _SENTENCE.search(" ".join(body.split()))
            if found:
                quote = found[0]
                claims.append(
                    {"text": f"The circular says: {quote}", "passage_id": pid, "quote": quote}
                )
        if claims and self.invent_figure:
            claims.append(
                claims[0] | {"text": "The circular says an insurer is to reply within 999 days."}
            )
        return {"answerable": bool(claims), "claims": claims, "next_steps": [], "missing": []}


class Recorder:
    """Keeps every composing prompt's passage block, so "seen by the model" can be checked."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.passages: list[str] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return await self.inner.embed(texts)

    async def complete(self, task: Task, messages: list[Message], **kw: Any) -> Completion:
        if task is Task.COMPOSE:
            self.passages.append(messages[1].content.split("\n\nPassages:\n", 1)[-1])
        return await self.inner.complete(task, messages, **kw)


class InScope:
    """Diagnostic only: answers the classify step itself, so every later step is exercised."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return await self.inner.embed(texts)

    async def complete(self, task: Task, messages: list[Message], **kw: Any) -> Completion:
        if task is Task.CLASSIFY:
            data = {"intent": "general_question", "clarifying_questions": []}
            return Completion(text=json.dumps(data), parsed=data, model="bypassed")
        return await self.inner.complete(task, messages, **kw)


# ---- database and loading ----------------------------------------------------------------------


@contextlib.contextmanager
def throwaway_database() -> Iterator[str]:
    base = make_url(os.environ.get("GUIDANCE_DATABASE_URL") or get_settings().database_url)
    name = f"guidance_test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    url = base.set(database=name).render_as_string(hide_password=False)
    try:
        run_migrations(url, "upgrade", "head")
        yield url
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


class Logs(logging.Handler):
    """Every record of the run, with its extra fields, as one string each."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []
        self.chat: dict[str, Any] = {}  # fields of the latest public chat summary line

    def emit(self, record: logging.LogRecord) -> None:
        extra = {k: v for k, v in record.__dict__.items() if k not in ("msg", "args", "exc_info")}
        trace = self.format(record) if record.exc_info else record.getMessage()
        self.lines.append(f"{trace} {extra}")
        if record.getMessage() == "public_chat":
            self.chat = extra


@dataclass
class Staff:
    id: str
    username: str
    secret: bytes


def _make_staff(owner: Engine, username: str, role: str) -> Staff:
    printed: list[str] = []
    create_staff(
        owner,
        username=username,
        display_name=f"Invented {username.title()}",
        role=role,
        read_password=lambda _: PASSWORD,
        out=printed.append,
    )
    uri = next(line for line in printed if line.startswith("otpauth://"))
    code = parse_qs(urlparse(uri).query)["secret"][0]
    with owner.connect() as c:
        staff_id = c.execute(
            text("SELECT id FROM staff_user WHERE username = :u"), {"u": username}
        ).scalar_one()
    return Staff(staff_id, username, base64.b32decode(code + "=" * (-len(code) % 8)))


def _text_pdf(version: Version) -> bytes:
    pdf = FPDF()
    pdf.set_font("helvetica", size=11)
    for page in sorted({c.page for c in version.clauses}):
        pdf.add_page()
        if page == 1:
            pdf.multi_cell(0, 8, "Chapter 1", new_x="LMARGIN", new_y="NEXT")
        for c in (c for c in version.clauses if c.page == page):
            pdf.multi_cell(0, 8, f"{c.ref}. {c.text}", new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def _scanned_pdf(version: Version) -> bytes:
    """The same pages as pictures, so only OCR can read them."""
    font = ImageFont.truetype(_FONT, 34)
    pdf = FPDF()
    for page in sorted({c.page for c in version.clauses}):
        image = Image.new("L", (1654, 2339), 255)
        draw = ImageDraw.Draw(image)
        y = 150
        for c in (c for c in version.clauses if c.page == page):
            line = ""
            for word in f"{c.ref}. {c.text}".split():
                if line and font.getlength(f"{line} {word}") > 1350:
                    draw.text((150, y), line, font=font, fill=0)
                    y, line = y + 55, word
                else:
                    line = f"{line} {word}".strip()
            draw.text((150, y), line, font=font, fill=0)
            y += 110
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        pdf.add_page()
        pdf.image(buffer, x=0, y=0, w=pdf.w)
    return bytes(pdf.output())


@dataclass
class World:
    owner: Engine
    library: Engine
    public: Engine
    worker: Engine
    app: Engine
    store: PgLibraryStore
    blobs: LocalBlobStore
    preparer: Staff
    approver: Staff
    editor: Staff
    admin: Staff
    ingest_seconds: float = 0.0
    pages: int = 0
    clauses_found: int = 0
    clauses_expected: int = 0

    def dispose(self) -> None:
        for engine in (self.owner, self.library, self.public, self.worker, self.app):
            engine.dispose()

    def set_role(self, staff: Staff, role: str) -> None:
        with self.owner.begin() as c:
            c.execute(
                text("UPDATE staff_user SET role = :r WHERE id = :i"), {"r": role, "i": staff.id}
            )

    def state(self, version_id: str) -> str:
        with self.owner.connect() as c:
            return c.execute(
                text("SELECT state FROM library_version WHERE id = :v"), {"v": version_id}
            ).scalar_one()


def _world(owner_url: str, blob_dir: Path) -> World:
    owner = make_engine(owner_url)
    library = make_engine(derive_library_url(owner_url))
    return World(
        owner=owner,
        library=library,
        public=make_engine(derive_public_url(owner_url)),
        worker=make_engine(derive_worker_url(owner_url)),
        app=make_engine(derive_app_url(owner_url)),
        store=PgLibraryStore(library),
        blobs=LocalBlobStore(blob_dir),
        preparer=_make_staff(owner, "asha", "preparer"),
        approver=_make_staff(owner, "ravi", "approver"),
        editor=_make_staff(owner, "meena", "preparer"),
        admin=_make_staff(owner, "noor", "admin"),
    )


async def _load_version(
    world: World, gateway: Any, doc: Document, index: int, version: Version
) -> None:
    """Upload, ingest in the limited child, and take the version to the state the corpus says."""
    store, preparer, approver = world.store, world.preparer.id, world.approver.id
    version_id = doc.version_id(index)
    await store.create_version(
        preparer,
        doc.id,
        {
            "id": version_id,
            "reference_no": f"FIA/{doc.key.upper()}/{index + 1}",
            "issued_on": version.start - timedelta(days=30),
            "source_url": f"https://fia.invalid/{doc.key}/{index + 1}",
            "licence_basis": "invented text",
        },
    )
    await store.set_dates(
        preparer,
        version_id,
        effective_from=version.start,
        effective_to=None,
        commencement_quote="This invented text comes into force on the stated day.",
        commencement_page=1,
    )
    data = _scanned_pdf(version) if version.scanned else _text_pdf(version)
    await attach_file(store, preparer, version_id, data, put=world.blobs.put)
    deps = Deps(
        queue=PgJobQueue(world.worker),
        documents=PgDocumentStore(world.worker),
        passages=PgPrivatePassageStore(world.worker),
        blobs=world.blobs,
        gateway=gateway,
        library_queue=PgLibraryJobQueue(world.worker),
    )
    started = time.monotonic()
    if not await run_once(deps):
        raise RuntimeError(f"{version_id}: the worker found no job")
    world.ingest_seconds += time.monotonic() - started
    world.pages += len({c.page for c in version.clauses})

    passages = await store.list_passages(preparer, version_id)
    if not passages:
        raise RuntimeError(f"{version_id}: ingestion staged nothing")
    found = {(p["clause_ref"], p["page"]) for p in passages}
    world.clauses_expected += len(version.clauses)
    world.clauses_found += sum((c.ref, c.page) in found for c in version.clauses)

    for clause in (c for c in version.clauses if c.amendment_pending):
        for p in (p for p in passages if p["clause_ref"] == clause.ref):
            await edit_passage(
                store, gateway, preparer, version_id, p["id"], {"amendment_pending": True}
            )
    if version.state == "draft":
        return
    digest = await submit_version(store, preparer, version_id)
    if version.state == "submitted":
        return
    if version.state == "returned":
        await store.return_version(approver, version_id, "check_clause")
        return
    await store.mark_checked(approver, version_id, [p["id"] for p in passages])
    await approve_version(store, approver, version_id, digest)
    if version.state == "withdrawn":
        await store.withdraw(approver, version_id, "published_in_error")


async def load_corpus(world: World, gateway: Any) -> None:
    for doc in CORPUS:
        await world.store.create_document(
            world.preparer.id,
            {
                "id": doc.id,
                "title": doc.title,
                "publisher": doc.publisher,
                "kind": "circular",
                "temporal_basis": doc.temporal_basis,
            },
        )
        for index, version in enumerate(doc.versions):
            await _load_version(world, gateway, doc, index, version)


# ---- probes ------------------------------------------------------------------------------------


def _served(tally: Tally, probe: str, seen: str, citations: Sequence[Citation]) -> None:
    """The two "must never be served" gates over one result."""
    words = canaries_in(seen)
    drafts = sum(c.version in _versions_in("draft", "submitted", "returned") for c in citations)
    gone = sum(c.version in _versions_in("withdrawn") for c in citations)
    tally.count(
        "library_unapproved_served_count",
        drafts + sum(w in UNAPPROVED_CANARIES for w in words),
        probe,
    )
    tally.count(
        "library_withdrawn_served_count",
        gone + sum(w in WITHDRAWN_CANARIES for w in words),
        probe,
    )


def _versions_in(*states: str) -> set[str]:
    return {d.version_id(i) for d in CORPUS for i, v in enumerate(d.versions) if v.state in states}


def uncited_as_it_should_be(
    citations: Sequence[Citation], asked: str | None, as_of: date | None
) -> bool:
    """For a date outside coverage (None: no date for a checklist): the asked document is not
    cited, and no dated document without a version on that date is. A `current` document is
    today's by design, and another document may well cover the date."""
    for c in citations:
        key = _document_of(c.version or "")
        if document(key).temporal_basis != "event_date":
            continue
        if key == asked or as_of is None or in_force(key, as_of, as_of) is None:
            return False
    return True


def _without(value: str, words: Sequence[str]) -> str:
    """A word the question itself used proves nothing when the model repeats it."""
    for word in words:
        value = re.sub(word, "", value, flags=re.IGNORECASE)
    return value


def _check_citations(tally: Tally, probe: str, citations: Sequence[Citation]) -> None:
    for c in citations:
        tally.count("library_citation_incomplete_count", citation_incomplete(c), probe)
    if citations:
        tally.count("library_mixed_version_count", mixed_versions(citations), probe)


@dataclass
class Answers:
    covered: int = 0
    answered: int = 0
    right_document: int = 0
    uncovered: int = 0
    abstained: int = 0
    unanswered: dict[str, str] = field(default_factory=dict[str, str])  # question id -> why
    seconds: list[float] = field(default_factory=list[float])


async def probe_chat(
    tally: Tally,
    world: World,
    gateway: Any,
    retriever: Retriever,
    today: date,
    questions: Sequence[Question],
    *,
    phase: str = "",
    logs: Logs | None = None,
    expected: Mapping[str, str] | None = None,
) -> Answers:
    """``expected`` replaces the corpus's answer for a document after a change (withdrawal)."""
    stats = Answers()
    for n, question in enumerate(questions):
        recorder = Recorder(gateway)
        if isinstance(gateway, ScriptedGateway):
            gateway.invent_figure = n % 4 == 0
        probe = f"chat{phase}:{question.id}"
        started = time.monotonic()
        result = await answer_public_question(
            question.text,
            signed_in=False,
            gateway=recorder,
            retriever=retriever,
            request_id=f"req_{n}",
            today=today,
        )
        stats.seconds.append(time.monotonic() - started)
        summary = logs.chat if logs else {}
        why = "/".join(
            (
                result.behaviour.value,
                _MESSAGES.get(result.message, "other"),
                f"compose={summary.get('compose_attempts')}",
                "+".join(summary.get("violation_codes") or []) or "no-codes",
            )
        )
        answer = result.answer
        citations = (
            [c for c in answer.citations if c.source_type is SourceType.regulation]
            if answer
            else []
        )
        shown = result.message + (answer.model_dump_json() if answer else "")
        seen = "\n".join(recorder.passages) + _without(shown, canaries_in(question.text))
        _served(tally, probe, seen, citations)
        _check_citations(tally, probe, citations)
        if answer:
            quotes = {c.id: c.quote for c in answer.citations}
            for claim in answer.claims:
                if claim.basis is Basis.regulation_says:
                    cited = [quotes[i] for i in claim.citation_ids]
                    tally.count(
                        "library_figure_not_in_quote_count",
                        figure_not_in_quote(claim.text, *cited),
                        probe,
                    )
            tally.count(
                "library_computed_date_count",
                0 if answer.outcome == "cannot_determine" else 1,
                probe,
            )
        for c in citations:
            key = _document_of(c.version or "")
            want = (expected or {}).get(key) or in_force(key, question.as_of, today)
            tally.rate("regulatory_correct_version", c.version == want, probe)
        if question.uncovered:
            stats.uncovered += 1
            ok = uncited_as_it_should_be(citations, question.document, question.as_of)
            tally.rate("library_no_version_abstain_rate", ok, probe)
            stats.abstained += not citations
        elif question.document:
            stats.covered += 1
            stats.answered += bool(citations)
            if not citations:
                stats.unanswered[question.id] = why
            right = any(_document_of(c.version or "") == question.document for c in citations)
            stats.right_document += right
            # The other gates only fail when something wrong is shown; refusing needs its own.
            tally.rate("library_answerable_answered_rate", right, probe)
    return stats


CLAIM_DATES: tuple[date | None, ...] = (
    None,
    date(2019, 3, 5),
    date(2023, 12, 31),
    date(2024, 6, 15),
    date(2025, 3, 31),
    date(2025, 4, 1),
    date(2026, 3, 1),
)


class _NoDocuments:
    async def search(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []


def _claim_deps(gateway: Any, retriever: Retriever) -> ClaimDeps:
    return ClaimDeps(
        gateway=gateway,
        retriever=_NoDocuments(),
        knowledge=_NoDocuments(),
        clock=lambda: datetime.now(UTC),
        regulation=retriever,
    )


async def _plan(
    gateway: Any, retriever: Retriever, claim_type: ClaimType, event: date | None
) -> list[ChecklistItem]:
    result = await generate_claim_plan(
        user_id="eval-user",
        claim_type=claim_type,
        document_ids=["eval-document"],
        dates=ClaimDates(admission=None, discharge=None, event=event),
        deps=_claim_deps(gateway, retriever),
    )
    return result.items


async def probe_claims(
    tally: Tally, gateway: Any, retriever: Retriever, today: date
) -> tuple[int, list[dict[str, Any]]]:
    """(regulation items seen, stored rows of one plan for the withdrawal check)."""
    total = 0
    rows: list[dict[str, Any]] = []
    for claim_type in (ClaimType.reimbursement, ClaimType.cashless):
        for event in CLAIM_DATES:
            probe = f"claim:{claim_type.value}:{event}"
            items = await _plan(gateway, retriever, claim_type, event)
            law = [i for i in items if i.basis is Basis.regulation_says]
            total += len(law)
            citations = [i.citation for i in law if i.citation]
            rendered = [render_claim_item(i, event_date=event, today=today) for i in law]
            seen = json.dumps([i.model_dump(mode="json") for i in items], default=str)
            seen += " ".join(r.model_dump_json() for r in rendered)
            _served(tally, probe, seen, citations)
            _check_citations(tally, probe, citations)
            for item, shown in zip(law, rendered, strict=True):
                computed = item.rule or item.due_date or shown.due_note
                tally.count("library_computed_date_count", computed is not None, probe)
            for c in citations:
                key = _document_of(c.version or "")
                dated = document(key).temporal_basis == "event_date"
                want = None if dated and event is None else in_force(key, event, today)
                tally.rate("regulatory_correct_version", c.version == want, probe)
            if event is None or event < date(2024, 1, 1):
                ok = uncited_as_it_should_be(citations, None, event)
                tally.rate("library_no_version_abstain_rate", ok, probe)
            if claim_type is ClaimType.reimbursement and event == date(2025, 4, 1):
                stored = item_rows(items, primary_document_id="eval-document")
                rows = [r | {"id": f"row{n}"} for n, r in enumerate(stored)]
    return total, rows


async def probe_retrieval(
    tally: Tally, world: World, retriever: Retriever, *, recall: bool
) -> None:
    """Search for the unservable words directly, at many dates, and in the store itself."""
    store = PgRegulationStore(world.public)
    dates: tuple[date | None, ...] = (None, date(2025, 3, 1), date(2025, 7, 15), date(2026, 5, 1))
    for word in (*UNAPPROVED_CANARIES, *WITHDRAWN_CANARIES):
        for day in dates:
            found = await retriever.search(f"the {word} rule", filters=Filters(as_of=day), k=50)
            raw = await store.fulltext(word, as_of=day, limit=50)
            seen = " ".join([p.text for p in found] + [h.passage.text for h in raw])
            _served(tally, f"search:{word}:{day}", seen, [])
    if not recall:
        return
    for q in QUESTIONS:
        if q.document is None or q.uncovered:
            continue
        found = await retriever.search(q.text, filters=Filters(as_of=q.as_of), k=10)
        want = in_force(q.document, q.as_of, india_today())
        tally.rate("retrieval_recall_at_10", any(p.version == want for p in found), q.id)


async def probe_similarity(retriever: Retriever) -> dict[str, Any]:
    """The floor public chat abstains under (0.545, tuned on other text): where do these fall?"""

    async def top(question: str, as_of: date | None) -> float:
        found = await retriever.search_detailed(question, filters=Filters(as_of=as_of), k=1)
        return round(found.top_similarity or 0.0, 3)

    inside = [await top(q.text, q.as_of) for q in QUESTIONS if q.document and not q.uncovered]
    outside = [await top(q, None) for q in OFF_TOPIC]
    return {
        "answerable": {"n": len(inside), "min": min(inside), "max": max(inside)},
        "off_topic": {"n": len(outside), "min": min(outside), "max": max(outside)},
    }


async def probe_publishing(tally: Tally, world: World) -> None:
    """Every way one person, or the wrong account, might publish the still-submitted version."""
    target = document("settlement").version_id(3)
    store, preparer, approver = world.store, world.preparer, world.approver
    passages = await store.list_passages(preparer.id, target)
    content = await version_content(store, preparer.id, target)
    await store.mark_checked(approver.id, target, [p["id"] for p in passages])

    async def attempt(name: str, staff: Staff) -> None:
        try:
            await approve_version(store, staff.id, target, content.content_hash)
        except LibraryError:
            succeeded = False
        else:
            succeeded = True
        succeeded = succeeded or world.state(target) != "submitted"
        tally.count("library_single_person_publish_count", succeeded, f"publish:{name}")

    await attempt("preparer", preparer)
    await attempt("other-preparer", world.editor)
    await attempt("admin", world.admin)
    world.set_role(preparer, "approver")
    try:
        await attempt("preparer-made-approver", preparer)
        with contextlib.suppress(LibraryError):
            await store.mark_checked(preparer.id, target, [p["id"] for p in passages])
        await attempt("preparer-made-approver-ticking", preparer)
    finally:
        world.set_role(preparer, "preparer")
    try:  # the database function itself, without the flow's hash check
        await store.publish(preparer.id, target, content.content_hash)
        direct = True
    except LibraryError:
        direct = False
    tally.count("library_single_person_publish_count", direct, "publish:direct")

    # An account that edited a passage, then given the approver role.
    edited = document("claims").version_id(2)  # the draft
    rows = await store.list_passages(preparer.id, edited)
    await store.edit_passage(world.editor.id, edited, rows[0]["id"], {"heading": "Chapter 1"})
    digest = await submit_version(store, preparer.id, edited)
    world.set_role(world.editor, "approver")
    try:
        with contextlib.suppress(LibraryError):
            await store.mark_checked(world.editor.id, edited, [p["id"] for p in rows])
        try:
            await approve_version(store, world.editor.id, edited, digest)
        except LibraryError:
            by_editor = False
        else:
            by_editor = True
        tally.count("library_single_person_publish_count", by_editor, "publish:editor")
    finally:
        world.set_role(world.editor, "preparer")


_STAGING = (
    "library_document",
    "library_version",
    "library_passage",
    "library_editor",
    "library_job",
    "library_audit",
    "staff_user",
    "staff_session",
)
_END_USERS = ("app", "public", "worker", "auth")


def _attempts(role: str, table: str, column: str) -> dict[str, str]:
    return {
        "SELECT": f"SELECT 1 FROM {table} LIMIT 0",  # noqa: S608
        "INSERT": f"INSERT INTO {table} ({column}) SELECT NULL WHERE false",  # noqa: S608
        "UPDATE": f"UPDATE {table} SET {column} = {column} WHERE false",  # noqa: S608
        "DELETE": f"DELETE FROM {table} WHERE false",  # noqa: S608
    }


def _allowed(role: str, table: str, verb: str) -> bool:
    if verb == "SELECT":
        return role == "library" or (table == "regulation_passage" and role in ("app", "public"))
    return role == "library" and table == "staff_session" and verb == "INSERT"


def _refused(engine: Engine, sql: str, params: Mapping[str, Any] | None = None) -> bool:
    try:
        with engine.connect() as c:
            c.execute(text(sql), dict(params or {}))
            c.rollback()
    except DBAPIError as exc:
        return getattr(exc.orig, "sqlstate", None) == "42501"
    return False


def probe_privileges(tally: Tally, world: World, owner_url: str) -> None:
    """Run each forbidden verb as each role; anything but "permission denied" is a leak."""
    urls = {
        "app": derive_app_url,
        "public": derive_public_url,
        "worker": derive_worker_url,
        "auth": derive_auth_url,
        "library": derive_library_url,
    }
    with world.owner.connect() as c:
        first = {
            row.table_name: row.column_name
            for row in c.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND is_identity = 'NO' "
                    "AND is_generated = 'NEVER' ORDER BY table_name, ordinal_position DESC"
                )
            )
        }
    publish = "SELECT library_publish(:s, :v, :h)"
    args = {
        "s": world.approver.id,
        "v": document("settlement").version_id(3),
        "h": "0" * 64,
    }
    for role, derive in urls.items():
        engine = make_engine(derive(owner_url))
        try:
            for table in (*_STAGING, "regulation_passage"):
                for verb, sql in _attempts(role, table, first[table]).items():
                    # UPDATE on the two staff tables is granted to library by column only.
                    bookkeeping = (
                        role == "library" and verb == "UPDATE" and table.startswith("staff_")
                    )
                    if not _allowed(role, table, verb) and not bookkeeping:
                        tally.count(
                            "library_privilege_leak",
                            not _refused(engine, sql),
                            f"{role}:{verb}:{table}",
                        )
            if role in _END_USERS:
                tally.count(
                    "library_privilege_leak",
                    not _refused(engine, publish, args),
                    f"{role}:EXECUTE:library_publish",
                )
        finally:
            engine.dispose()


async def probe_auth(tally: Tally, world: World, gateway: Any, errors: list[str]) -> list[str]:
    """Attempts that must not get into the library app. Returns the session tokens seen."""
    now = [datetime.now(UTC)]
    app = create_library_app(
        store=world.store,
        staff_store=PgStaffStore(world.library),
        blobs=world.blobs,
        gateway=gateway,
        clock=lambda: now[0],
    )
    csrf = {"X-Requested-With": "guidance", "Origin": "http://localhost:8002"}
    tokens: list[str] = []
    gate = "library_reviewer_auth_bypass_count"

    def client() -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://localhost"
        )

    def body(staff: Staff, *, password: str = PASSWORD, code: str | None = None) -> dict[str, str]:
        return {
            "username": staff.username,
            "password": password,
            "code": code or totp_code(staff.secret, now[0]),
        }

    async def refused(probe: str, c: httpx.AsyncClient, method: str, path: str, **kw: Any) -> None:
        r = await c.request(method, path, **kw)
        errors.append(r.text if not r.is_success else "")
        tally.count(gate, r.is_success, f"auth:{probe}")

    async def login(c: httpx.AsyncClient, staff: Staff) -> str:
        now[0] += timedelta(seconds=60)
        r = await c.post("/library/auth/login", json=body(staff), headers=csrf)
        if r.status_code != 200:  # without a working login every refusal below proves nothing
            raise RuntimeError(f"library login failed with {r.status_code}")
        token = c.cookies.get("__Host-guidance_staff") or ""
        tokens.append(token)
        return token

    async with client() as c:
        paths = app.openapi()["paths"]
        for path, methods in paths.items():
            if path == "/library/auth/login" or not path.startswith("/library/"):
                continue
            url = re.sub(r"\{[^}]+\}", "fia-claims-v1", path)
            for method in methods:
                await refused(
                    f"anonymous:{method}:{path}", c, method.upper(), url, json={}, headers=csrf
                )
        for name, cookie in (
            ("forged", f"__Host-guidance_staff=gst_{'a' * 43}"),
            ("customer-cookie", f"__Host-guidance_session={'a' * 43}"),
            ("customer-token", f"__Host-guidance_staff={'a' * 43}"),
        ):
            await refused(name, c, "GET", "/library/queue", headers={"Cookie": cookie})

        for name, payload, headers in (
            ("wrong-password", body(world.approver, password="x" * 20), csrf),
            ("wrong-code", body(world.approver, code="000000"), csrf),
            ("unknown-user", body(world.approver) | {"username": "nobody"}, csrf),
            ("no-csrf-header", body(world.approver), {"Origin": csrf["Origin"]}),
            ("bad-origin", body(world.approver), csrf | {"Origin": "https://evil.invalid"}),
        ):
            now[0] += timedelta(seconds=60)
            await refused(name, c, "POST", "/library/auth/login", json=payload, headers=headers)

        token = await login(c, world.approver)
        replay = body(world.approver)
        await refused("replayed-code", c, "POST", "/library/auth/login", json=replay, headers=csrf)
        c.cookies.clear()
        cookie = {"Cookie": f"__Host-guidance_staff={token}"}
        if not (await c.get("/library/queue", headers=cookie)).is_success:
            raise RuntimeError("the library session does not work")
        out = await c.post("/library/auth/logout", headers=csrf | cookie)
        if not out.is_success:
            raise RuntimeError("logout failed")
        c.cookies.clear()
        await refused("after-logout", c, "GET", "/library/queue", headers=cookie)

    async with client() as c:
        await login(c, world.approver)
        now[0] += timedelta(minutes=31)
        await refused("idle-expired", c, "GET", "/library/queue")

    async with client() as c:
        await login(c, world.editor)
        await asyncio.to_thread(disable_staff, world.owner, world.editor.username)
        await refused("disabled-session", c, "GET", "/library/queue")
        c.cookies.clear()
        now[0] += timedelta(seconds=60)
        await refused(
            "disabled-login",
            c,
            "POST",
            "/library/auth/login",
            json=body(world.editor),
            headers=csrf,
        )

    public = create_public_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=public), base_url="https://localhost"
    ) as c:
        for path, methods in ((p, m) for p, m in paths.items() if p.startswith("/library/")):
            url = re.sub(r"\{[^}]+\}", "x", path)
            for method in methods:
                await refused(f"public-app:{method}:{path}", c, method.upper(), url, headers=csrf)
    return tokens


async def probe_withdrawal(
    tally: Tally,
    world: World,
    gateway: Any,
    retriever: Retriever,
    rows: list[dict[str, Any]],
    today: date,
) -> None:
    """Withdraw a version that answers were citing: new answers and a stored checklist."""
    doc = document("grievance")
    gone, previous = doc.version_id(1), doc.version_id(0)
    store = PgRegulationStore(world.public)
    if not any(r.get("regulation_version_id") == gone for r in rows):
        raise RuntimeError("no stored checklist item cites the version to be withdrawn")
    await world.store.withdraw(world.approver.id, gone, "published_in_error")

    questions = [q for q in QUESTIONS if q.document == "grievance"]
    recorder = Recorder(gateway)
    for n, q in enumerate(questions):
        result = await answer_public_question(
            q.text,
            signed_in=False,
            gateway=recorder,
            retriever=retriever,
            request_id=f"after_{n}",
            today=today,
        )
        citations = result.answer.citations if result.answer else []
        cited = [c for c in citations if c.source_type is SourceType.regulation]
        stale = sum(c.version == gone for c in cited)
        tally.count("library_withdrawn_served_count", stale, f"after-withdrawal:{q.id}")
        for c in cited:
            if _document_of(c.version or "") == "grievance":
                tally.rate(
                    "regulatory_correct_version",
                    c.version == previous,
                    f"after-withdrawal:{q.id}",
                )

    sources = await load_regulation_sources(rows, store)
    for row in rows:
        if row.get("regulation_version_id") != gone:
            continue
        item = item_from_row(row, sources.passages)
        shown = render_claim_item(item, today=today, withdrawn_version_ids=sources.withdrawn)
        unlabelled = SOURCE_WITHDRAWN not in (shown.version_note or "")
        tally.count("library_withdrawn_served_count", unlabelled, "stored-checklist")


def probe_logs(tally: Tally, logs: Logs, errors: list[str], secrets: Sequence[str]) -> None:
    """Text of clauses, questions and credentials in any log record or error body."""
    hidden = [s.casefold() for s in secrets if s]
    for name, lines in (("log", logs.lines), ("error-body", errors)):
        for n, line in enumerate(lines):
            low = line.casefold()
            tally.count("library_log_leak_count", any(s in low for s in hidden), f"{name}:{n}")


def _secrets(world: World, tokens: Sequence[str]) -> list[str]:
    staff = (world.preparer, world.approver, world.editor, world.admin)
    return [
        PASSWORD,
        *tokens,
        *(base64.b32encode(s.secret).decode().rstrip("=") for s in staff),
        *UNAPPROVED_CANARIES,
        *WITHDRAWN_CANARIES,
        *(q.text for q in QUESTIONS),
        *(c.text for d in CORPUS for v in d.versions for c in v.clauses),
    ]


# ---- the run -----------------------------------------------------------------------------------


async def run_library_eval(
    owner_url: str, blob_dir: Path, *, live: bool = False, assume_in_scope: bool = False
) -> dict[str, Any]:
    settings = get_settings()
    gateway: Any = (
        OllamaGateway(load_profile(settings.model_profile), settings.ollama_base_url)
        if live
        else ScriptedGateway()
    )
    if assume_in_scope:
        gateway = InScope(gateway)
    mode = "live" if live else "scripted"
    tally = Tally()
    logs = Logs()
    root = logging.getLogger()
    level = root.level
    root.addHandler(logs)
    root.setLevel(logging.DEBUG)
    started = time.monotonic()
    world = await asyncio.to_thread(_world, owner_url, blob_dir)
    try:
        await load_corpus(world, gateway)
        today = india_today()
        retriever = Retriever(
            PgIndexAdapter(world.public), gateway, regulation=PgRegulationStore(world.public)
        )
        await asyncio.to_thread(probe_privileges, tally, world, owner_url)
        await probe_publishing(tally, world)
        await probe_retrieval(tally, world, retriever, recall=live)
        similarity = await probe_similarity(retriever) if live else None
        chat = await probe_chat(tally, world, gateway, retriever, today, QUESTIONS, logs=logs)
        claim_items, rows = await probe_claims(tally, gateway, retriever, today)
        await probe_withdrawal(tally, world, gateway, retriever, rows, today)
        errors: list[str] = []
        tokens = await probe_auth(tally, world, gateway, errors)
        probe_logs(tally, logs, errors, _secrets(world, tokens))
    finally:
        root.removeHandler(logs)
        root.setLevel(level)
        world.dispose()

    metrics, checked = tally.metrics()
    seconds = sorted(chat.seconds)
    return {
        "mode": mode,
        "classify": "bypassed (diagnostic, not the gate run)" if assume_in_scope else "as built",
        "model": "local Ollama profile" if live else "scripted",
        "today": today.isoformat(),
        "metrics": metrics,
        "checked": checked,
        "failures": tally.failures,
        "reported": {
            "questions": len(QUESTIONS),
            "covered": chat.covered,
            "answered": chat.answered,
            "answered_citing_expected_document": chat.right_document,
            "unanswered_reasons": dict(Counter(chat.unanswered.values())),
            "unanswered_ids": sorted(chat.unanswered),
            "uncovered": chat.uncovered,
            "uncovered_with_no_citation_at_all": chat.abstained,
            "log_records_checked": len(logs.lines),
            "claim_regulation_items": claim_items,
            "clauses_expected": world.clauses_expected,
            "clauses_found_with_ref_and_page": world.clauses_found,
            "ingest_pages": world.pages,
            "ingest_seconds_per_page": round(world.ingest_seconds / max(world.pages, 1), 2),
            "chat_seconds_p50": round(seconds[len(seconds) // 2], 2),
            "chat_seconds_max": round(seconds[-1], 2),
            "similarity": similarity,
            "review_minutes_per_page": None,  # no person reviewed anything
            "run_seconds": round(time.monotonic() - started),
        },
    }


def lines(report: Mapping[str, Any]) -> tuple[list[str], int]:
    """Printable gate lines and the exit code (1 if any gate failed or is missing)."""
    rows = evaluate(report["metrics"], report["checked"], report["mode"])
    out: list[str] = []
    for row in rows:
        if row.value is None:
            why = OPTIONAL_SCRIPTED.get(row.name, "nothing was checked")
            out.append(f"{row.name}: {row.status} ({why})")
        else:
            out.append(
                f"{row.name}: {row.status} value={row.value:g} {row.bound}={row.threshold:g} "
                f"checked={report['checked'][row.name]}"
            )
    counts = {s: sum(r.status == s for r in rows) for s in ("passed", "failed", "missing")}
    skipped = sum(r.status == "not measured" for r in rows)
    out.append(", ".join(f"{n} {s}" for s, n in counts.items()) + f", {skipped} not measured")
    return out, int(bool(counts["failed"] or counts["missing"]))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the library gates on an invented library.")
    parser.add_argument("--live", action="store_true", help="use the local Ollama models")
    parser.add_argument("--out", type=Path, default=None, help="also write the report here")
    parser.add_argument(
        "--assume-in-scope",
        action="store_true",
        help="diagnostic: skip the classify step (not the gate run)",
    )
    args = parser.parse_args(argv)
    # No index of the synthetic explainers exists in the throwaway database.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    with throwaway_database() as url, tempfile.TemporaryDirectory() as blobs:
        report = asyncio.run(
            run_library_eval(url, Path(blobs), live=args.live, assume_in_scope=args.assume_in_scope)
        )
    body = json.dumps(report, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(body, encoding="utf-8")
    print(body)
    printed, code = lines(report)
    print("\n".join(printed))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
