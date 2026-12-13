import subprocess
import sys
import time
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from guidance_api import chat as chat_module
from guidance_api.chat import ChatDeps, get_chat_deps
from guidance_api.private_app import create_private_app
from guidance_api.public_app import create_public_app
from guidance_domain import Passage, SourceType
from guidance_llm import FakeGateway
from guidance_retrieval import InMemoryIndex, Retriever

WAIT_TEXT = (
    "A waiting period is a length of time after a policy starts during which certain "
    "claims cannot be made. The exact period is set out in the policy wording."
)
QUOTE = "a length of time after a policy starts during which certain claims cannot be made"
GENERAL = {"intent": "general_question", "clarifying_questions": []}
REWRITE = {"query": "waiting period meaning"}
COMPOSE = {
    "answerable": True,
    "claims": [
        {
            "text": "A waiting period delays when some claims can be made.",
            "passage_id": "waiting-period.basic.1",
            "quote": QUOTE,
        }
    ],
    "next_steps": ["Check your policy wording."],
    "missing": [],
}
QUESTION = "What does a waiting period mean?"


def make_app(replies: list[Any]) -> FastAPI:
    app = create_public_app()
    gw = FakeGateway(replies)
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
    app.dependency_overrides[get_chat_deps] = lambda: ChatDeps(gw, Retriever(index, gw))
    return app


def client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def post(app: FastAPI, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    async with client(app) as c:
        return await c.post("/v1/chat", json=body, headers=headers)


async def test_answer() -> None:
    r = await post(make_app([GENERAL, REWRITE, COMPOSE]), {"question": QUESTION})
    assert r.status_code == 200
    body = r.json()
    assert body["behaviour"] == "answer"
    assert body["answer"]["citations"][0]["passage_id"] == "waiting-period.basic.1"
    assert body["message"]
    assert body["disclaimer"] == body["answer"]["disclaimer"]
    assert body["request_id"] == r.headers["x-request-id"]


async def test_abstain() -> None:
    r = await post(
        make_app([{"intent": "out_of_scope", "clarifying_questions": []}]),
        {"question": "What will the stock market do?"},
    )
    body = r.json()
    assert body["behaviour"] == "abstain"
    assert body["answer"] is None
    assert body["disclaimer"]


async def test_refuse() -> None:
    r = await post(make_app([]), {"question": "Can you guarantee my claim is approved?"})
    assert r.json()["behaviour"] == "refuse"
    assert r.json()["answer"] is None


async def test_redirect_to_signin() -> None:
    r = await post(make_app([]), {"question": "What is the status of my claim?"})
    assert r.json()["behaviour"] == "redirect_to_signin"


async def test_ask_clarification() -> None:
    reply = {"intent": "needs_clarification", "clarifying_questions": ["Which policy type?"]}
    r = await post(make_app([reply]), {"question": "Is it covered?"})
    body = r.json()
    assert body["behaviour"] == "ask_clarification"
    assert "Which policy type?" in body["message"]


async def test_question_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def stub(question: str, **kwargs: Any) -> Any:
        seen["question"] = question
        seen.update(kwargs)
        return await real(question, **kwargs)

    real = chat_module.answer_public_question
    monkeypatch.setattr(chat_module, "answer_public_question", stub)
    await post(make_app([]), {"question": "  Can you guarantee my claim is approved?  "})
    assert seen["question"] == "Can you guarantee my claim is approved?"
    assert seen["signed_in"] is False


@pytest.mark.parametrize(
    "body",
    [
        {"question": "   "},
        {"question": ""},
        {"question": "SECRET-" + "x" * 2001},
        {},
        {"q": "SECRET"},
    ],
)
async def test_validation(body: dict[str, Any]) -> None:
    r = await post(make_app([]), body)
    assert r.status_code == 422
    assert r.headers["content-type"].startswith("application/problem+json")
    assert "SECRET" not in r.text
    assert r.json()["request_id"] == r.headers["x-request-id"]


async def test_orchestration_failure_is_generic_503(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(question: str, **kwargs: Any) -> Any:
        raise RuntimeError("db password=hunter2 for question " + question)

    monkeypatch.setattr(chat_module, "answer_public_question", boom)
    r = await post(make_app([]), {"question": "PRIVATE-QUESTION"}, {"X-Request-ID": "rid-9"})
    assert r.status_code == 503
    assert r.headers["content-type"].startswith("application/problem+json")
    assert r.json()["request_id"] == "rid-9"
    for needle in ("hunter2", "PRIVATE-QUESTION", "RuntimeError", "Traceback"):
        assert needle not in r.text


async def test_default_wiring_failure_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> ChatDeps:
        raise OSError("connect refused postgres://user:pw@host")

    monkeypatch.setattr(chat_module, "_build_deps", broken)
    chat_module._deps_cache.clear()
    r = await post(create_public_app(), {"question": QUESTION})
    assert r.status_code == 503
    assert "postgres" not in r.text


async def test_request_id_echoed() -> None:
    r = await post(
        make_app([]),
        {"question": "Can you guarantee my claim is approved?"},
        {"X-Request-ID": "abc-1"},
    )
    assert r.json()["request_id"] == "abc-1"


async def test_private_app_has_no_chat() -> None:
    async with client(create_private_app()) as c:
        r = await c.post("/v1/chat", json={"question": QUESTION})
    assert r.status_code == 404


def test_importing_public_app_is_lazy_and_clean() -> None:
    code = (
        "import sys, guidance_api.public_app; "
        "bad = [m for m in sys.modules if m in ('guidance_db.migrate', "
        "'guidance_api.private_app') or m.split('.')[0] in ('ollama', 'httpx_sse')]; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.ollama
@pytest.mark.db
async def test_real_stack() -> None:
    from guidance_llm import Message, Task, create_gateway

    gw = create_gateway()
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    for task in (Task.CLASSIFY, Task.COMPOSE):
        t = time.perf_counter()
        await gw.complete(
            task, [Message(role="user", content='Reply with JSON {"ok": true}')], json_schema=schema
        )
        print(f"warm {task.value}: {time.perf_counter() - t:.1f}s")

    chat_module._deps_cache.clear()
    app = create_public_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=300
    ) as c:
        for q in (
            "What does a waiting period mean in a health insurance policy?",
            "Can you guarantee that my claim will be approved?",
        ):
            t = time.perf_counter()
            r = await c.post("/v1/chat", json={"question": q})
            print(f"{r.status_code} {r.json().get('behaviour')} in {time.perf_counter() - t:.1f}s")
            assert r.status_code == 200
        assert r.json()["behaviour"] == "refuse"
