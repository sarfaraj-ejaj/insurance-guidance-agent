"""R7: the test-only fixture server works end to end over ASGI, with fakes only."""

import subprocess
import sys
from pathlib import Path

import httpx
from auth_helpers import CONSENT, CSRF, PHONE_A
from fixture_server import PAGE_TEXT, QUOTE, Fixture

ROOT = Path(__file__).resolve().parents[3]


def client(app: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("203.0.113.9", 4000)),  # type: ignore[arg-type]
        base_url="https://t",
    )


async def sign_in(fx: Fixture, c: httpx.AsyncClient, cc: httpx.AsyncClient) -> str:
    assert (await c.post("/v1/auth/otp/request", json={"phone": PHONE_A})).status_code == 202
    code = (await cc.get("/otp", params={"phone": PHONE_A})).json()["code"]
    r = await c.post(
        "/v1/auth/otp/verify", json={"phone": PHONE_A, "code": code, "consent": CONSENT}
    )
    assert r.status_code == 200
    return str(r.json()["user_id"])


async def test_sign_in_seed_read_page_chat_and_claim() -> None:
    fx = Fixture()
    async with client(fx.private) as c, client(fx.control) as cc, client(fx.public) as pub:
        user = await sign_in(fx, c, cc)
        assert c.cookies  # the Secure cookie sticks on https; the browser is the localhost case
        hdr = dict(CSRF)
        doc = (await cc.post("/seed", params={"user_id": user})).json()["document_id"]

        page = await c.get(f"/v1/documents/{doc}/pages/3")
        assert page.status_code == 200 and page.json()["text"] == PAGE_TEXT

        chat = await c.post(
            "/v1/private/chat", json={"question": "Is knee surgery covered?"}, headers=hdr
        )
        body = chat.json()
        assert chat.status_code == 200 and body["behaviour"] == "answer"
        assert body["answer"]["citations"][0]["quote"] == QUOTE
        assert body["answer"]["citations"][0]["document_id"] == doc
        assert body["notices"] == [] and body["scan_notice"] is False

        pchat = await pub.post("/v1/chat", json={"question": "What does a waiting period mean?"})
        assert pchat.json()["behaviour"] == "answer"

        case = await c.post(
            "/v1/private/claims",
            json={"claim_type": "reimbursement", "policy_document_id": doc,
                  "discharge_date": "2026-12-01"},
            headers=hdr,
        )  # fmt: skip
        assert case.status_code == 202


async def test_upload_becomes_ready_via_the_fake_worker() -> None:
    import asyncio

    from auth_helpers import tiny_pdf

    fx = Fixture()
    async with client(fx.private) as c, client(fx.control) as cc:
        await sign_in(fx, c, cc)
        up = await c.post(
            "/v1/documents?kind=policy", content=tiny_pdf(),
            headers={**CSRF, "Content-Type": "application/pdf"},
        )  # fmt: skip
        assert up.status_code == 202
        doc = up.json()["id"]
        for _ in range(40):
            if (await c.get(f"/v1/documents/{doc}")).json()["status"] == "ready":
                break
            await asyncio.sleep(0.1)
        assert (await c.get(f"/v1/documents/{doc}/pages/1")).status_code == 200


async def test_otp_endpoint_404_without_a_code() -> None:
    fx = Fixture()
    async with client(fx.control) as cc:
        assert (await cc.get("/otp", params={"phone": PHONE_A})).status_code == 404


def test_refuses_to_start_outside_the_test_env() -> None:
    import os

    r = subprocess.run(  # noqa: S603
        [sys.executable, str(ROOT / "apps/api/tests/fixture_server.py")],
        capture_output=True, text=True, env={**os.environ, "GUIDANCE_ENV": "prod"}, timeout=60,
    )  # fmt: skip
    assert r.returncode != 0 and "GUIDANCE_ENV=test" in (r.stderr + r.stdout)


def test_script_prints_one_ready_line_and_serves() -> None:
    import os
    import socket

    def free_port() -> int:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    ports = [free_port() for _ in range(3)]
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, str(ROOT / "apps/api/tests/fixture_server.py"),
         "--public-port", str(ports[0]), "--private-port", str(ports[1]),
         "--control-port", str(ports[2])],
        stdout=subprocess.PIPE, text=True, env={**os.environ, "GUIDANCE_ENV": "test"},
    )  # fmt: skip
    try:
        assert proc.stdout is not None
        lines = []
        while not (lines and lines[-1].startswith("FIXTURE_READY")):
            line = proc.stdout.readline()
            assert line, "the server ended before it was ready"
            lines.append(line.strip())
        ready = lines[-1]
        assert f"public=http://127.0.0.1:{ports[0]}" in ready
        assert f"private=http://127.0.0.1:{ports[1]}" in ready
        assert f"control=http://127.0.0.1:{ports[2]}" in ready
        for port, name in zip(ports, ("public", "private", "fixture-control"), strict=True):
            r = httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=10)
            assert r.json()["service"] == name
    finally:
        proc.terminate()
        proc.wait(timeout=15)
