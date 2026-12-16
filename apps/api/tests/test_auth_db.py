"""Slice 4 end to end against a throwaway database: real PgAuthStore (auth role), real private
stores (app role), real sessions. Needs the Postgres container (``just test-db``)."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from auth_helpers import CONSENT, PHONE_A, PHONE_B, make_settings, tiny_pdf
from guidance_api.documents import DocumentDeps, get_document_deps
from guidance_api.private_app import create_private_app
from guidance_api.private_chat import get_private_chat_deps
from guidance_auth import InMemoryOtpSender
from guidance_core.settings import get_settings
from guidance_db import (
    PgAuthStore,
    PgDocumentStore,
    PgJobQueue,
    PgPrivatePassageStore,
    auth_engine,
    make_engine,
)
from guidance_db.migrate import run_migrations
from guidance_db.urls import derive_app_url, derive_auth_url
from guidance_documents import LocalBlobStore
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
ANALYSIS = {
    "outcome": "appears_covered",
    "findings": [{"passage_id": "p1", "page": 3, "quote": QUOTE, "effect": "covers", "note": "n"}],
    "missing": [],
    "assumptions": [],
}
COMPOSE = {
    "claims": [{"finding": 0, "text": "The policy text you uploaded appears to cover this."}],
    "next_steps": ["Ask your insurer."],
}


class WideGateway(FakeGateway):
    async def embed(self, texts: list[str]) -> list[list[float]]:
        small = await super().embed(texts)
        return [v + [0.0] * (1024 - len(v)) for v in small]


@pytest.fixture
def migrated_db() -> Iterator[str]:
    import os

    base = make_url(os.environ.get("GUIDANCE_DATABASE_URL") or get_settings().database_url)
    name = f"guidance_test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    owner = base.set(database=name).render_as_string(hide_password=False)
    try:
        run_migrations(owner, "upgrade", "head")
        yield owner
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


class Rig:
    def __init__(self, owner: str, tmp: Path) -> None:
        self.sender = InMemoryOtpSender()
        self.auth_engine = auth_engine(derive_auth_url(owner))
        self.app_engine = make_engine(derive_app_url(owner))
        self.blob_dir = tmp / "blobs"
        self.docs = PgDocumentStore(self.app_engine)
        self.passages = PgPrivatePassageStore(self.app_engine)
        self.app = create_private_app(
            settings=make_settings(auth_database_url=derive_auth_url(owner)),
            auth_store=PgAuthStore(self.auth_engine),
            sender=self.sender,
        )
        deps = DocumentDeps(self.docs, PgJobQueue(self.app_engine), LocalBlobStore(self.blob_dir))
        self.app.dependency_overrides[get_document_deps] = lambda: deps

    def blobs(self) -> int:
        return (
            len([p for p in self.blob_dir.rglob("*") if p.is_file()])
            if self.blob_dir.exists()
            else 0
        )

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("203.0.113.9", 1)),
            base_url="http://t",
        )

    async def login(self, c: httpx.AsyncClient, phone: str) -> dict[str, Any]:
        assert (await c.post("/v1/auth/otp/request", json={"phone": phone})).status_code == 202
        code = self.sender.last_code(phone)
        r = await c.post(
            "/v1/auth/otp/verify",
            json={"phone": phone, "code": code, "consent": CONSENT},
            headers={"X-Client": "native"},
        )
        assert r.status_code == 200, r.text
        body: dict[str, Any] = r.json()
        return body

    def dispose(self) -> None:
        self.auth_engine.dispose()
        self.app_engine.dispose()


def bearer(body: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {body['token']}"}


async def test_real_login_upload_chat_isolation_and_logout(
    migrated_db: str, tmp_path: Path
) -> None:
    rig = Rig(migrated_db, tmp_path)
    gw = WideGateway([GENERAL, REWRITE, ANALYSIS, COMPOSE, GENERAL, REWRITE])
    try:
        async with rig.client() as c:
            a, b = await rig.login(c, PHONE_A), await rig.login(c, PHONE_B)
            assert a["user_id"] != b["user_id"] and a["new_user"] and b["new_user"]
            pdf = {"Content-Type": "application/pdf"}
            ra = await c.post(
                "/v1/documents?kind=policy", content=tiny_pdf(), headers={**bearer(a), **pdf}
            )
            rb = await c.post(
                "/v1/documents?kind=bill", content=tiny_pdf(2), headers={**bearer(b), **pdf}
            )
            assert ra.status_code == rb.status_code == 202
            ida, idb = ra.json()["id"], rb.json()["id"]
            la = (await c.get("/v1/documents", headers=bearer(a))).json()["documents"]
            lb = (await c.get("/v1/documents", headers=bearer(b))).json()["documents"]
            assert [d["id"] for d in la] == [ida] and [d["id"] for d in lb] == [idb]
            assert (await c.get(f"/v1/documents/{ida}", headers=bearer(b))).status_code == 404

            # Chat: a passage owned by A's real user id is invisible to B.
            emb = (await gw.embed([CLAUSE]))[0]
            row = {"id": "p1", "page": 3, "heading": "Cover", "text": CLAUSE, "embedding": emb}
            await rig.passages.replace_document(a["user_id"], ida, [row])
            deps = PrivateDeps(
                gw,
                PgPrivateRetriever(rig.passages, gw),
                PgFieldsProvider(rig.docs),
                clock=lambda: datetime(2026, 12, 14, tzinfo=UTC),
            )
            rig.app.dependency_overrides[get_private_chat_deps] = lambda: deps
            body = {"question": QUESTION}
            ca = await c.post("/v1/private/chat", json=body, headers=bearer(a))
            cb = await c.post(
                "/v1/private/chat", json={**body, "document_ids": [ida]}, headers=bearer(b)
            )
            assert ca.json()["behaviour"] == "answer"
            assert cb.status_code == 200 and cb.json()["behaviour"] == "abstain"
            assert QUOTE not in cb.text and ida not in cb.text
            assert (await c.post("/v1/private/chat", json=body)).status_code == 401

            assert (await c.post("/v1/auth/logout", headers=bearer(a))).status_code == 200
            assert (await c.get("/v1/documents", headers=bearer(a))).status_code == 401
            assert (await c.get("/v1/documents", headers=bearer(b))).status_code == 200
    finally:
        rig.dispose()


async def test_real_lockout_replay_and_logout_all(migrated_db: str, tmp_path: Path) -> None:
    rig = Rig(migrated_db, tmp_path)
    try:
        async with rig.client() as c:
            await c.post("/v1/auth/otp/request", json={"phone": PHONE_A})
            code = rig.sender.last_code(PHONE_A)
            assert code is not None
            bad = "000000" if code != "000000" else "111111"
            for _ in range(5):
                r = await c.post("/v1/auth/otp/verify", json={"phone": PHONE_A, "code": bad})
                assert r.status_code == 401
            good = await c.post(
                "/v1/auth/otp/verify", json={"phone": PHONE_A, "code": code, "consent": CONSENT}
            )
            assert good.status_code == 401

            first = await rig.login(c, PHONE_B)
            replay = await c.post(
                "/v1/auth/otp/verify",
                json={"phone": PHONE_B, "code": rig.sender.last_code(PHONE_B), "consent": CONSENT},
            )
            assert replay.status_code == 401
            r2 = await c.post("/v1/auth/logout-all", headers=bearer(first))
            assert r2.status_code == 200 and r2.json()["sessions_revoked"] == 1
            assert (await c.get("/v1/auth/me", headers=bearer(first))).status_code == 401
    finally:
        rig.dispose()


async def test_real_account_erasure(migrated_db: str, tmp_path: Path) -> None:
    rig = Rig(migrated_db, tmp_path)
    try:
        async with rig.client() as c:
            a, b = await rig.login(c, PHONE_A), await rig.login(c, PHONE_B)
            pdf = {"Content-Type": "application/pdf"}
            for _ in range(2):
                r = await c.post(
                    "/v1/documents?kind=policy", content=tiny_pdf(), headers={**bearer(a), **pdf}
                )
                assert r.status_code == 202
            await c.post(
                "/v1/documents?kind=bill", content=tiny_pdf(), headers={**bearer(b), **pdf}
            )
            assert rig.blobs() == 3

            gone = await c.delete("/v1/auth/account", headers=bearer(a))
            assert gone.status_code == 200 and gone.json() == {"status": "deleted"}
            assert rig.blobs() == 1
            assert await rig.docs.list(a["user_id"]) == []
            assert len(await rig.docs.list(b["user_id"])) == 1
            assert (await c.delete("/v1/auth/account", headers=bearer(a))).status_code == 401
            assert (await c.get("/v1/documents", headers=bearer(a))).status_code == 401

            again = await rig.login(c, PHONE_A)  # same number signs up as a brand new user
            assert again["new_user"] is True and again["user_id"] != a["user_id"]
            assert (await c.get("/v1/documents", headers=bearer(again))).json() == {"documents": []}
    finally:
        rig.dispose()
