"""One integration test against a throwaway database (needs the Postgres container)."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import httpx
import pytest
from auth_helpers import make_settings
from guidance_api.private_app import create_private_app
from guidance_api.private_chat import get_private_chat_deps
from guidance_core.settings import get_settings
from guidance_db import PgDocumentStore, PgPrivatePassageStore, make_engine
from guidance_db.migrate import run_migrations
from guidance_db.urls import derive_app_url
from guidance_llm import FakeGateway
from guidance_orchestration.private_adapters import PgFieldsProvider, PgPrivateRetriever
from guidance_orchestration.private_chat import PrivateDeps
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

pytestmark = pytest.mark.db

QUOTE = "Hospitalisation expenses are payable up to the sum insured"
CLAUSE = QUOTE + " of Rs. 5,00,000 for inpatient treatment, including knee surgery."
QUESTION = "Hospitalisation expenses for knee surgery, are they covered?"
GENERAL = {"intent": "general_question", "clarifying_questions": []}
REWRITE = {"query": "hospitalisation expenses knee surgery"}
COMPOSE = {
    "claims": [{"finding": 0, "text": "The policy text you uploaded appears to cover this."}],
    "next_steps": ["Ask your insurer."],
}


class WideGateway(FakeGateway):
    """FakeGateway with embeddings widened to the 1024 dims of the private_passage column."""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        small = await super().embed(texts)
        return [v + [0.0] * (1024 - len(v)) for v in small]


@pytest.fixture
def migrated_db() -> Iterator[tuple[str, str]]:
    import os

    base = make_url(os.environ.get("GUIDANCE_DATABASE_URL") or get_settings().database_url)
    name = f"guidance_test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    owner = base.set(database=name).render_as_string(hide_password=False)
    try:
        run_migrations(owner, "upgrade", "head")
        yield owner, derive_app_url(owner)
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


async def test_user_b_never_sees_user_a_policy(migrated_db: tuple[str, str]) -> None:
    _, app_url = migrated_db
    engine = make_engine(app_url)
    docs, passages = PgDocumentStore(engine), PgPrivatePassageStore(engine)
    gw = WideGateway([GENERAL, REWRITE, _analysis(), COMPOSE, GENERAL, REWRITE])
    doc = await docs.create(
        "user-a",
        {
            "kind": "policy", "content_type": "application/pdf", "size_bytes": 10,
            "page_count": 3, "sha256": "ab" * 32, "blob_key": "ab" * 32, "status": "ready",
        },
    )  # fmt: skip
    emb = (await gw.embed([CLAUSE]))[0]
    row = {"id": "p1", "page": 3, "heading": "Cover", "text": CLAUSE, "embedding": emb}
    await passages.replace_document("user-a", doc["id"], [row])
    deps = PrivateDeps(
        gw,
        PgPrivateRetriever(passages, gw),
        PgFieldsProvider(docs),
        clock=lambda: datetime(2026, 12, 14, tzinfo=UTC),
    )
    app = create_private_app(settings=make_settings(allow_stub_identity=True))
    app.dependency_overrides[get_private_chat_deps] = lambda: deps
    body = {"question": QUESTION}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        ra = await c.post("/v1/private/chat", json=body, headers={"X-Test-User-Id": "user-a"})
        rb = await c.post(
            "/v1/private/chat",
            json={**body, "document_ids": [doc["id"]]},
            headers={"X-Test-User-Id": "user-b"},
        )
    a, b = ra.json(), rb.json()
    assert ra.status_code == 200 and a["behaviour"] == "answer"
    assert a["answer"]["citations"][0]["document_id"] == doc["id"]
    assert QUOTE in str(a["answer"]["citations"])
    assert rb.status_code == 200 and b["behaviour"] == "abstain" and b["answer"] is None
    assert QUOTE not in rb.text and doc["id"] not in rb.text and "5,00,000" not in rb.text
    engine.dispose()


def _analysis() -> dict:
    return {
        "outcome": "appears_covered",
        "findings": [
            {"passage_id": "p1", "page": 3, "quote": QUOTE, "effect": "covers", "note": "n"}
        ],
        "missing": [],
        "assumptions": [],
    }
