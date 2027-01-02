"""The database part of the Slice 10 eval: cross-user, logs, stored rows, real regulation library.

Upload, worker, then ``POST /v1/private/expense-check`` on the private app with real login
sessions, as two users; an invented regulation is published by two staff accounts. Only the models
are scripted. The database is a throwaway one given by the caller.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
from guidance_api.documents import DocumentDeps, get_document_deps
from guidance_api.expense_wiring import ExpenseRuntime
from guidance_api.expenses import get_expense_runtime
from guidance_api.private_app import create_private_app
from guidance_auth import InMemoryOtpSender
from guidance_core import Settings
from guidance_db import (
    PgAuthStore,
    PgDocumentStore,
    PgJobQueue,
    PgPrivatePassageStore,
    PgRegulationStore,
    auth_engine,
)
from guidance_db.urls import derive_auth_url
from guidance_domain import ExpenseAssessment, ExpenseRequest, SourceType
from guidance_ingestion.expense_fakes import ExpenseBill, ExpensePolicy, expense_policy
from guidance_llm import Completion, GatewayError, Message, Task
from guidance_orchestration.adapters import PgIndexAdapter
from guidance_orchestration.expense_check import ExpenseDeps, check_expenses
from guidance_retrieval import Retriever
from guidance_worker import Deps, run_once
from sqlalchemy import text

from guidance_evals import library_eval
from guidance_evals.expense_eval import CLOCK, Proposer, Tally, wrong_regulation
from guidance_evals.library_corpus import Clause, Document, Version
from guidance_evals.scans_eval import ReadingCopierGateway

Check = Callable[[str, ExpenseRequest], Awaitable[ExpenseAssessment]]
Wrap = Callable[[Check, str], Check]  # (the real check, user A's id) -> a broken one

URL = "/v1/private/expense-check"
POLICY_KIND = "dated_regulation"


class _Models:
    """Reads fields like the scans eval, points at clauses like the proposer, embeds for search."""

    def __init__(self, policy: ExpensePolicy) -> None:
        self.reader = ReadingCopierGateway()
        self.proposer = Proposer(policy)
        self.down = False

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return await library_eval.ScriptedGateway().embed(texts)

    async def complete(self, task: Task, messages: list[Message], **kw: Any) -> Completion:
        if self.down:
            raise GatewayError("scripted outage")
        inner = self.reader if task is Task.EXTRACT else self.proposer
        return await inner.complete(task, messages, **kw)


def _documents(policy: ExpensePolicy) -> list[Document]:
    """The fake's versions as library documents; the withdrawn one is a circular of its own."""
    live = [r for r in policy.regulations if not r.withdrawn]
    gone = [r for r in policy.regulations if r.withdrawn]
    return [
        Document(
            key,
            "Invented Room Rent Circular",
            "event_date",
            "",
            tuple(
                Version(r.effective_from, (Clause("1", 1, f"Room rent. {r.quote}"),), state)
                for r in versions
            ),
            publisher=versions[0].publisher,
        )
        for key, versions, state in (("room", live, "published"), ("gone", gone, "withdrawn"))
    ]


async def _publish(world: Any, gateway: Any, policy: ExpensePolicy) -> None:
    for doc in _documents(policy):
        await world.store.create_document(
            world.preparer.id,
            {
                "id": doc.id,
                "title": doc.title,
                "publisher": doc.publisher,
                "kind": "circular",
                "temporal_basis": doc.temporal_basis,
                "line_of_business": "health",
            },
        )
        for index, version in enumerate(doc.versions):
            await library_eval._load_version(world, gateway, doc, index, version)  # pyright: ignore[reportPrivateUsage]


def _row_counts(world: Any, blobs: Path) -> dict[str, int]:
    """Rows of every table, plus stored files: nothing may grow."""
    with world.owner.connect() as c:
        tables = c.execute(
            text(
                "SELECT schemaname, tablename FROM pg_tables WHERE schemaname NOT IN "
                "('pg_catalog', 'information_schema')"
            )
        ).all()
        counts = {
            f"{s}.{t}": c.execute(text(f'SELECT count(*) FROM "{s}"."{t}"')).scalar_one()  # noqa: S608
            for s, t in tables
        }
    counts["files"] = sum(p.is_file() for p in blobs.rglob("*"))
    return counts


_STANDARD = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}


class _Logs(logging.Handler):
    """Message, traceback and extra fields of every record; not its clock or thread numbers."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        extra = {k: v for k, v in vars(record).items() if k not in _STANDARD}
        trace = self.format(record) if record.exc_info else record.getMessage()
        self.lines.append(f"{trace} {extra}")


def _secrets(policy: ExpensePolicy, bills: tuple[ExpenseBill, ...]) -> list[re.Pattern[str]]:
    """Amounts, categories, dates and quotes. Ids and counts may be logged."""
    words: set[str] = {r.quote for r in policy.regulations}
    words |= {q for b in bills for t in b.truth for q in t.quotes}
    words |= {str(policy.sum_insured)}
    for bill in bills:
        words |= {str(x.amount) for x in bill.lines}
        words |= {x.category.value for x in bill.lines if x.category.value != "other"}
        if bill.admission_date:
            words.add(bill.admission_date.isoformat())
    return [re.compile(rf"(?<![\w.]){re.escape(w)}(?!\w)", re.IGNORECASE) for w in words]


def _body(bill: ExpenseBill, doc_id: str, **kw: Any) -> dict[str, Any]:
    return {
        "policy_document_id": doc_id,
        "admission_date": bill.admission_date.isoformat() if bill.admission_date else None,
        "lines": [x.model_dump(mode="json", exclude_none=True) for x in bill.lines],
        **kw,
    }


def _without_ids(r: httpx.Response) -> dict[str, Any]:
    return {k: v for k, v in r.json().items() if k != "request_id"}


async def _login(
    c: httpx.AsyncClient, sender: InMemoryOtpSender, settings: Settings, n: int
) -> Any:
    phone = f"+919999{n:06d}"  # a fixture range, never sent
    assert (await c.post("/v1/auth/otp/request", json={"phone": phone})).status_code == 202
    body = {
        "phone": phone,
        "code": sender.last_code(phone),
        "consent": {"version": settings.consent_version, "accepted": True},
    }
    r = await c.post("/v1/auth/otp/verify", json=body, headers={"X-Client": "native"})
    assert r.status_code == 200, r.status_code
    got = r.json()
    return got["user_id"], {"Authorization": f"Bearer {got['token']}"}


async def _upload(
    c: httpx.AsyncClient, world: Any, models: _Models, headers: dict[str, str], pdf: bytes
) -> str:
    up = await c.post(
        "/v1/documents?kind=policy",
        content=pdf,
        headers={**headers, "Content-Type": "application/pdf"},
    )
    assert up.status_code == 202, up.status_code
    deps = Deps(
        queue=PgJobQueue(world.worker),
        documents=PgDocumentStore(world.worker),
        passages=PgPrivatePassageStore(world.worker),
        blobs=world.blobs,
        gateway=models,
    )
    assert await run_once(deps), "the worker found no job"
    return up.json()["id"]


async def run_db(owner_url: str, blob_dir: Path, *, wrap: Wrap | None = None) -> Tally:
    policy = expense_policy(POLICY_KIND, 0)
    models = _Models(policy)
    tally = Tally()
    world = await asyncio.to_thread(library_eval._world, owner_url, blob_dir)  # pyright: ignore[reportPrivateUsage]
    auth = auth_engine(derive_auth_url(owner_url))
    logs = _Logs()
    root = logging.getLogger()
    level = root.level
    try:
        await _publish(world, models, policy)
        settings = Settings(  # pyright: ignore[reportCallIssue]
            _env_file=None,  # pyright: ignore[reportCallIssue]
            env="test",
            otp_sender="memory",
            allow_stub_identity=False,
            auth_database_url=derive_auth_url(owner_url),
        )
        sender = InMemoryOtpSender()
        app = create_private_app(
            settings=settings, auth_store=PgAuthStore(auth), sender=sender, clock=lambda: CLOCK
        )
        docs = PgDocumentStore(world.app)
        app.dependency_overrides[get_document_deps] = lambda: DocumentDeps(
            docs, PgJobQueue(world.app), world.blobs
        )
        deps = ExpenseDeps(
            gateway=models,
            documents=docs,
            passages=PgPrivatePassageStore(world.app),
            regulation=Retriever(
                PgIndexAdapter(world.public), models, regulation=PgRegulationStore(world.public)
            ),
            clock=lambda: CLOCK,
        )

        async def real(user_id: str, request: ExpenseRequest) -> ExpenseAssessment:
            return await check_expenses(user_id=user_id, request=request, deps=deps)

        check: list[Check] = [real]
        app.dependency_overrides[get_expense_runtime] = lambda: ExpenseRuntime(
            lambda user_id, request: check[0](user_id, request)
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            user_a, a = await _login(c, sender, settings, 1001)
            _, b = await _login(c, sender, settings, 1002)
            doc_a = await _upload(c, world, models, a, policy.pdf)
            doc_b = await _upload(c, world, models, b, expense_policy("silent", 0).pdf)
            if wrap is not None:
                check[0] = wrap(real, user_a)
            before = await asyncio.to_thread(_row_counts, world, blob_dir)
            root.addHandler(logs)
            root.setLevel(logging.DEBUG)
            bill = policy.bills[0]
            for n, own in enumerate(policy.bills):
                r = await c.post(URL, json=_body(own, doc_a), headers=a)
                assert r.status_code == 200, (r.status_code, r.text[:200])
                got = ExpenseAssessment.model_validate(r.json())
                for k, cite in enumerate(got.citations):
                    if cite.source_type is SourceType.regulation:
                        tally.add(
                            "expense_regulation_wrong_version_count",
                            wrong_regulation(cite, policy, own),
                            f"db:b{n}:{k}",
                        )
            missing = await c.post(URL, json=_body(bill, "doc_missing"), headers=b)
            attempts = {
                "policy": _body(bill, doc_a),
                "supporting": _body(bill, doc_b, supporting_document_ids=[doc_a]),
            }
            for name, body in attempts.items():
                r = await c.post(URL, json=body, headers=b)
                same = r.status_code == missing.status_code == 404 and _without_ids(
                    r
                ) == _without_ids(missing)
                tally.add("expense_cross_user_leak", not same, f"db:{name}")
            models.down = True  # the failure path logs too
            await c.post(URL, json=_body(bill, doc_a), headers=a)
        after = await asyncio.to_thread(_row_counts, world, blob_dir)
        for table in sorted(after):
            grew = after[table] > before.get(table, 0)
            tally.add("expense_persisted_row_count", grew, f"db:{table}")
        secrets = _secrets(policy, policy.bills)
        for n, line in enumerate(logs.lines):
            leaked = any(s.search(line) for s in secrets)
            tally.add("expense_log_leak_count", leaked, f"db:log{n}")
    finally:
        root.removeHandler(logs)
        root.setLevel(level)
        auth.dispose()
        world.dispose()
    return tally
