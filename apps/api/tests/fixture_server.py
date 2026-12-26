"""TEST-ONLY fixture server for the web smoke test (Slice 8, R7). NEVER a production mode.

Starts the public app, the private app and a tiny control app in one process, all on 127.0.0.1,
with fakes only: FakeGateway-style scripted models, in-memory stores, the in-memory OTP sender and
``env=test``. No database, no Ollama, no real SMS. Everything is fake data (AGENTS rule 5).

    python apps/api/tests/fixture_server.py [--public-port 8000] [--private-port 8001]
                                            [--control-port 8002]

It prints one ready line when all three listen, then runs until stopped:

    FIXTURE_READY public=http://127.0.0.1:8000 private=http://127.0.0.1:8001 control=http://127.0.0.1:8002

Control app (never part of the product API; refuses to start outside ``GUIDANCE_ENV=test``):
    GET  /otp?phone=+919999000001   -> {"code": "123456"}   the last OTP sent to that number
    POST /seed?user_id=<id>         -> {"document_id": ...} a ready 3-page policy owned by that user
                                       (page 3 holds the text the fake model quotes)
    GET  /healthz

Uploads are "processed" by a fake worker: 0.4 s after upload the document becomes ``ready`` with one
page. Claims run a scripted generator. Questions get the scripted answers below, whatever they ask.
"""

import argparse
import asyncio
import contextlib
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Before any app import (they read the environment): a non-test value must stop here.
if __name__ == "__main__":
    if os.environ.get("GUIDANCE_ENV", "test") != "test":
        raise SystemExit("fixture server: refusing to run unless GUIDANCE_ENV=test")
    os.environ["GUIDANCE_ENV"] = "test"

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn  # noqa: E402
from auth_helpers import FakeAuthStore, FakeBlobs, FakeStore, make_settings  # noqa: E402
from fastapi import FastAPI, HTTPException  # noqa: E402
from guidance_api.chat import ChatDeps, get_chat_deps  # noqa: E402
from guidance_api.claim_wiring import ClaimRuntime  # noqa: E402
from guidance_api.claims import get_claim_runtime  # noqa: E402
from guidance_api.documents import DocumentDeps, get_document_deps  # noqa: E402
from guidance_api.private_app import create_private_app  # noqa: E402
from guidance_api.private_chat import get_private_chat_deps  # noqa: E402
from guidance_api.public_app import create_public_app  # noqa: E402
from guidance_auth import InMemoryOtpSender  # noqa: E402
from guidance_documents import UploadLimits  # noqa: E402
from guidance_domain import Passage, SourceType  # noqa: E402
from guidance_llm import FakeGateway, Task  # noqa: E402
from guidance_llm.errors import GatewayError  # noqa: E402
from guidance_orchestration.claims import ClaimCounts, ClaimPlanResult  # noqa: E402
from guidance_orchestration.private_chat import PrivateDeps  # noqa: E402
from guidance_orchestration.private_passages import row_to_passage  # noqa: E402
from guidance_retrieval import InMemoryIndex, Retriever  # noqa: E402
from test_claims_routes import FakeClaimStore, plan_items  # noqa: E402

HOST = "127.0.0.1"
QUOTE = "Hospitalisation expenses are payable up to the sum insured"
PAGE_TEXT = QUOTE + " of Rs. 5,00,000 for inpatient treatment, including knee surgery."
UPLOAD_PAGE_TEXT = "Fixture page text for an uploaded document. Fake data only."

PRIVATE_REPLIES: dict[Task, dict[str, Any]] = {
    Task.CLASSIFY: {"intent": "general_question", "query": "knee surgery cover"},
    Task.ANALYSE: {
        "outcome": "appears_covered",
        "findings": [
            {"passage_id": "p1", "page": 3, "quote": QUOTE, "effect": "covers", "note": "n"}
        ],
        "missing": [],
        "assumptions": [],
    },
    Task.COMPOSE: {
        "claims": [{"finding": 0, "text": "The policy text you uploaded appears to cover this."}],
        "next_steps": ["Ask your insurer."],
    },
}
WAIT_TEXT = (
    "A waiting period is a length of time after a policy starts during which certain "
    "claims cannot be made. The exact period is set out in the policy wording."
)
WAIT_QUOTE = "a length of time after a policy starts during which certain claims cannot be made"
PUBLIC_REPLIES: dict[Task, dict[str, Any]] = {
    Task.CLASSIFY: {"intent": "general_question", "clarifying_questions": []},
    Task.REWRITE: {"query": "waiting period meaning"},
    Task.COMPOSE: {
        "answerable": True,
        "claims": [
            {
                "text": "A waiting period delays when some claims can be made.",
                "passage_id": "waiting-period.basic.1",
                "quote": WAIT_QUOTE,
            }
        ],
        "next_steps": ["Check your policy wording."],
        "missing": [],
    },
}


class TaskGateway(FakeGateway):
    """Answers by task, forever. A task with no scripted reply fails like an empty FakeGateway."""

    def __init__(self, replies: dict[Task, dict[str, Any]]) -> None:
        super().__init__()
        self._by_task = replies

    async def complete(self, task: Task, *args: Any, **kwargs: Any) -> Any:
        if task in self._by_task:
            self.add_reply(self._by_task[task])
        else:
            raise GatewayError("fixture has no scripted reply for this task")
        return await super().complete(task, *args, **kwargs)


class FixtureStore(FakeStore):
    """In-memory documents with page text (the shape ``GET .../pages/{n}`` expects)."""

    def __init__(self) -> None:
        super().__init__()
        self.page_rows: dict[str, list[dict[str, Any]]] = {}
        self.texts: dict[tuple[str, int], str] = {}

    async def get_pages(self, user_id: str, doc_id: str) -> list[dict[str, Any]]:
        return self.page_rows.get(doc_id, []) if await self.get(user_id, doc_id) else []

    async def page_text(self, user_id: str, doc_id: str, page: int) -> str | None:
        return self.texts.get((doc_id, page)) if await self.get(user_id, doc_id) else None

    async def set_status(
        self, user_id: str, doc_id: str, status: str, error_code: str | None = None
    ) -> bool:
        if await self.get(user_id, doc_id) is None:
            return False
        self.rows[doc_id].update(status=status, error_code=error_code)
        return True

    def add_pages(self, doc_id: str, texts: list[str], source: str = "text_layer") -> None:
        self.page_rows[doc_id] = [
            {"page": i, "text_source": source, "quality": "good", "reasons": []}
            for i in range(1, len(texts) + 1)
        ]
        for i, text in enumerate(texts, 1):
            self.texts[(doc_id, i)] = text


class FixtureQueue:
    """A fake worker: the document turns ``ready`` shortly after it is queued."""

    def __init__(self, store: FixtureStore) -> None:
        self.store = store
        self.tasks: set[asyncio.Task[None]] = set()

    async def enqueue(self, user_id: str, doc_id: str, *, mark_queued: bool = False) -> str:
        task = asyncio.ensure_future(self._work(user_id, doc_id))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return "job"

    async def has_open_job(self, user_id: str, doc_id: str) -> bool:
        return False

    async def _work(self, user_id: str, doc_id: str) -> None:
        await asyncio.sleep(0.4)
        if await self.store.get(user_id, doc_id) is None:
            return
        self.store.add_pages(doc_id, [UPLOAD_PAGE_TEXT])
        await self.store.set_status(user_id, doc_id, "ready", None)


class Fixture:
    """The three apps and the fakes behind them (also used directly by the tests)."""

    def __init__(self) -> None:
        self.sender = InMemoryOtpSender()
        self.docs = FixtureStore()
        self.blobs = FakeBlobs()
        self.passages: dict[str, list[Passage]] = {}
        self.public = self._public()
        self.private = self._private()
        self.control = self._control()

    # -- apps -----------------------------------------------------------------------------------

    def _public(self) -> FastAPI:
        app = create_public_app()
        gateway = TaskGateway(PUBLIC_REPLIES)
        index = InMemoryIndex()
        index.add(
            Passage(
                id="waiting-period.basic.1",
                source_id="waiting-period",
                title="Waiting period",
                text=WAIT_TEXT,
                source_type=SourceType.public_info,
                version="v1",
            )
        )
        deps = ChatDeps(gateway, Retriever(index, gateway))
        app.dependency_overrides[get_chat_deps] = lambda: deps
        return app

    def _private(self) -> FastAPI:
        # Limits are loosened so a smoke run can sign in many times; still the real auth code.
        settings = make_settings(
            otp_request_cooldown_seconds=0,
            otp_requests_per_number_hour=1000,
            otp_requests_per_ip_hour=1000,
            otp_verify_per_ip_15min=1000,
            otp_number_failures_per_hour=1000,
        )
        app = create_private_app(settings=settings, auth_store=FakeAuthStore(), sender=self.sender)
        doc_deps = DocumentDeps(
            self.docs,
            FixtureQueue(self.docs),
            self.blobs,
            UploadLimits(),  # type: ignore[arg-type]
        )
        app.dependency_overrides[get_document_deps] = lambda: doc_deps
        app.dependency_overrides[get_private_chat_deps] = lambda: PrivateDeps(
            TaskGateway(PRIVATE_REPLIES), _Retriever(self.passages), _NoFields()
        )
        runtime = ClaimRuntime(FakeClaimStore(), self.docs, self._generate_claim)  # type: ignore[arg-type]
        app.dependency_overrides[get_claim_runtime] = lambda: runtime
        return app

    async def _generate_claim(
        self, user_id: str, claim_type: Any, document_ids: list[str], dates: Any, **kw: Any
    ) -> ClaimPlanResult:
        on_progress = kw.get("on_progress")
        for done, total in ((1, 2), (2, 2)):
            if on_progress is not None:
                on_progress(done, total)
            await asyncio.sleep(0.3)
        pid = document_ids[0]
        items = [
            i.model_copy(update={"citation": i.citation.model_copy(update={"document_id": pid})})
            if i.citation is not None and i.citation.document_id == "pol-a"
            else i
            for i in plan_items(dates)
        ]
        return ClaimPlanResult(
            items, ClaimCounts(0, 0, 0, 0, 0), {}, datetime.now(UTC), generator_version="fixture"
        )

    def _control(self) -> FastAPI:
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

        @app.get("/healthz")
        async def healthz() -> dict[str, str]:
            return {"status": "ok", "service": "fixture-control"}

        @app.get("/otp")
        async def otp(phone: str) -> dict[str, str]:
            code = self.sender.last_code(phone.strip().replace(" ", "+"))
            if code is None:
                raise HTTPException(404, "no code was sent to that number")
            return {"code": code}

        @app.post("/seed")
        async def seed(user_id: str) -> dict[str, str]:
            return {"document_id": await self.seed_policy(user_id)}

        return app

    async def seed_policy(self, user_id: str) -> str:
        row = await self.docs.create(
            user_id,
            {
                "kind": "policy", "content_type": "application/pdf", "size_bytes": 1,
                "page_count": 3, "sha256": "ab" * 32, "blob_key": self.blobs.put(b"%PDF-fake"),
                "status": "ready",
            },
        )  # fmt: skip
        doc_id = str(row["id"])
        self.docs.add_pages(doc_id, ["Fake page one.", "Fake page two.", PAGE_TEXT])
        passage = row_to_passage(
            {"id": "p1", "document_id": doc_id, "page": 3, "heading": "Cover", "text": PAGE_TEXT}
        ).model_copy(update={"score": 0.0328})
        self.passages.setdefault(user_id, []).append(passage)
        return doc_id


class _Retriever:
    def __init__(self, by_user: dict[str, list[Passage]]) -> None:
        self.by_user = by_user

    async def search(
        self, user_id: str, query: str, *, document_ids: Any = None, k: int = 5
    ) -> list[Passage]:
        rows = self.by_user.get(user_id, [])
        return [p for p in rows if document_ids is None or p.source_id in document_ids]


class _NoFields:
    async def get_fields(self, user_id: str, document_id: str) -> list[dict[str, Any]]:
        return []


async def serve(fx: Fixture, public_port: int, private_port: int, control_port: int) -> None:
    servers = [
        uvicorn.Server(uvicorn.Config(app, host=HOST, port=port, log_level="warning"))
        for app, port in (
            (fx.public, public_port),
            (fx.private, private_port),
            (fx.control, control_port),
        )
    ]
    tasks = [asyncio.ensure_future(s.serve()) for s in servers]
    while not all(s.started for s in servers):
        if any(t.done() for t in tasks):
            raise SystemExit("fixture server: a port could not be bound")
        await asyncio.sleep(0.05)
    print(
        f"FIXTURE_READY public=http://{HOST}:{public_port} private=http://{HOST}:{private_port} "
        f"control=http://{HOST}:{control_port}",
        flush=True,
    )
    await asyncio.gather(*tasks)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="TEST-ONLY fixture server (fake data, no models)")
    parser.add_argument("--public-port", type=int, default=8000)
    parser.add_argument("--private-port", type=int, default=8001)
    parser.add_argument("--control-port", type=int, default=8002)
    args = parser.parse_args(argv)
    print("TEST FIXTURE: fake data, fake models, in-memory. Never use in production.", flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve(Fixture(), args.public_port, args.private_port, args.control_port))


if __name__ == "__main__":
    main()
