"""Slice 4 end to end: login, upload, worker, private chat, logout, login, erase the account.

Real Postgres stores, real sessions, in-memory OTP sender, mocked clock; models are scripted
(1024-dim vectors). Checks that after account deletion no row, passage or blob is left and every
token the person ever held is dead.
"""

from collections.abc import Callable
from http.cookies import SimpleCookie
from pathlib import Path

import pytest
from authsupport import PDF, AuthRig, fake_phone
from dbsupport import Stack, Wide1024Gateway
from guidance_api.deps import SESSION_COOKIE
from guidance_evals.coverage_eval import EVAL_CLOCK, CoverageCase, ScriptedCoverageGateway
from guidance_evals.extraction_eval import ExtractionCase, oracle_reply
from guidance_ingestion.coverage_fakes import coverage_policy
from guidance_orchestration.private_adapters import PgFieldsProvider, PgPrivateRetriever
from guidance_orchestration.private_chat import PrivateDeps
from guidance_worker import run_once

pytestmark = pytest.mark.db

PHONE = fake_phone(7001)
USER_TABLES = (
    "document",
    "document_field",
    "private_passage",
    "ingest_job",
    "app_user",
    "otp_challenge",
    "auth_session",
)


async def test_login_upload_chat_logout_login_delete_account(
    stack: Stack, make_rig: Callable[..., AuthRig], tmp_path: Path
) -> None:
    pol = coverage_policy("silent", 0)
    question = pol.questions[0]
    assert question.expected_quote is not None
    worker_gw = Wide1024Gateway(
        [oracle_reply(ExtractionCase("e2e", "standard", pol.pdf, dict(pol.truth)))], dim=32
    )
    chat_gw = ScriptedCoverageGateway(
        CoverageCase("e2e", "silent", 0, question, "silent:0"), embed_dim=1024
    )
    rig = make_rig()
    rig.set_chat(
        PrivateDeps(
            gateway=chat_gw,
            retriever=PgPrivateRetriever(stack.passages, chat_gw),
            fields=PgFieldsProvider(stack.docs),
            clock=lambda: EVAL_CLOCK,
        )
    )
    ask = {"question": question.text}

    async with rig.client() as c:
        # 1. login, upload, ingest, ask
        first = await rig.login(c, PHONE)
        assert (await c.get("/v1/auth/me", headers=first.h)).json() == {"user_id": first.user_id}
        up = await c.post("/v1/documents?kind=policy", content=pol.pdf, headers={**first.h, **PDF})
        assert up.status_code == 202
        doc_id = up.json()["id"]
        assert await run_once(stack.worker_deps(worker_gw)) is True
        assert await run_once(stack.worker_deps(worker_gw)) is False
        got = (await c.get(f"/v1/documents/{doc_id}", headers=first.h)).json()
        assert got["status"] == "ready"
        answer = await c.post("/v1/private/chat", json=ask, headers=first.h)
        body = answer.json()
        assert answer.status_code == 200 and body["behaviour"] == "answer", body
        assert body["answer"]["citations"][0]["document_id"] == doc_id
        assert body["answer"]["citations"][0]["quote"] == question.expected_quote
        assert [p for p in (tmp_path / "blobs").rglob("*") if p.is_file()]  # the blob exists

        # 2. logout: the same token is dead everywhere, immediately
        assert (await c.post("/v1/auth/logout", headers=first.h)).status_code == 200
        for method, path in (("GET", "/v1/auth/me"), ("GET", "/v1/documents")):
            assert (await c.request(method, path, headers=first.h)).status_code == 401
        assert (await c.post("/v1/private/chat", json=ask, headers=first.h)).status_code == 401

        # 3. login again: same person, same data, a different token
        rig.clock.advance(seconds=61)
        second = await rig.login(c, PHONE)
        assert second.token != first.token and second.user_id == first.user_id
        listed = (await c.get("/v1/documents", headers=second.h)).json()["documents"]
        assert [d["id"] for d in listed] == [doc_id]
        assert (await c.get("/v1/auth/me", headers=first.h)).status_code == 401

        # 4. erasing the account needs a fresh code: ten minutes later the session is too old
        rig.clock.advance(minutes=10)
        stale = await c.delete("/v1/auth/account", headers=second.h)
        assert stale.status_code == 401 and stale.json()["type"].endswith("reauth_required")
        assert (await c.get("/v1/documents", headers=second.h)).status_code == 200  # still alive
        third = await rig.login(c, PHONE)  # a fresh code
        assert third.user_id == first.user_id
        gone = await c.delete("/v1/auth/account", headers=third.h)
        assert gone.status_code == 200 and gone.json() == {"status": "deleted"}

        # 5. nothing is left, and every token the person ever held is dead
        for table in USER_TABLES:
            assert rig.scalar(f"SELECT count(*) FROM {table}") == 0, table  # noqa: S608
        assert not [p for p in (tmp_path / "blobs").rglob("*") if p.is_file()]
        assert await stack.docs.list(first.user_id) == []
        assert await stack.passages.fulltext(first.user_id, "policy", 10) == []
        assert (
            rig.scalar("SELECT count(*) FROM auth_audit_event WHERE event = 'account_deleted'") == 1
        )
        for token in (first, second, third):
            for method, path in (
                ("GET", "/v1/auth/me"),
                ("GET", "/v1/documents"),
                ("DELETE", "/v1/auth/account"),
            ):
                assert (await c.request(method, path, headers=token.h)).status_code == 401

        # 6. the same number signs up again as a brand new, empty user (cookie client this time)
        rig.clock.advance(seconds=61)
        assert (await rig.request_code(c, PHONE)).status_code == 202
        code = rig.sender.last_code(PHONE)
        assert code is not None
        r = await c.post(
            "/v1/auth/otp/verify",
            json={
                "phone": PHONE,
                "code": code,
                "consent": {"version": rig.settings.consent_version, "accepted": True},
            },
        )
        assert r.status_code == 200 and r.json()["new_user"] is True
        assert r.json()["user_id"] != first.user_id and "token" not in r.json()
        cookie: SimpleCookie = SimpleCookie()
        cookie.load(r.headers["set-cookie"])
        assert "httponly" in r.headers["set-cookie"].lower()
        jar = {"Cookie": f"{SESSION_COOKIE}={cookie[SESSION_COOKIE].value}"}
        assert (await c.get("/v1/documents", headers=jar)).json() == {"documents": []}
        assert (await c.get("/v1/auth/me", headers=jar)).json() == {"user_id": r.json()["user_id"]}
