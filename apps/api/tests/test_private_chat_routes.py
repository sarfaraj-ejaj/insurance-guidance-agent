import logging
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from guidance_api import documents as docs
from guidance_api import private_chat as pc
from guidance_api.private_app import create_private_app
from guidance_api.private_chat import get_private_chat_deps
from guidance_api.public_app import create_public_app
from guidance_domain import Behaviour, Passage
from guidance_llm import FakeGateway
from guidance_orchestration.private_chat import PrivateDeps
from guidance_orchestration.private_passages import row_to_passage

H_A = {"X-Test-User-Id": "user-a"}
H_B = {"X-Test-User-Id": "user-b"}
DOC_A = "doc-a1"
QUOTE = "Hospitalisation expenses are payable up to the sum insured"
TEXT = QUOTE + " of Rs. 5,00,000 for inpatient treatment, including knee surgery."
SECRET_Q = "Is my knee surgery covered, zebra-quokka-secret?"
GENERAL = {"intent": "general_question", "clarifying_questions": []}
REWRITE = {"query": "knee surgery cover"}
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


def passage(pid: str, doc: str) -> Passage:
    row = {"id": pid, "document_id": doc, "page": 3, "heading": "Cover", "text": TEXT}
    return row_to_passage(row).model_copy(update={"score": 0.0328})


class ScopedRetriever:
    """Like the real one: only the caller's passages are visible, then narrowed by document_ids."""

    def __init__(self, by_user: dict[str, list[Passage]]) -> None:
        self.by_user = by_user
        self.calls: list[tuple[str, Sequence[str] | None]] = []

    async def search(
        self, user_id: str, query: str, *, document_ids: Sequence[str] | None = None, k: int = 5
    ) -> list[Passage]:
        self.calls.append((user_id, document_ids))
        rows = self.by_user.get(user_id, [])
        return [p for p in rows if document_ids is None or p.source_id in document_ids]


class Fields:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def get_fields(self, user_id: str, document_id: str) -> list[dict[str, Any]]:
        self.calls.append((user_id, document_id))
        return []


def make_app(replies: list[Any]) -> tuple[Any, ScopedRetriever, FakeGateway]:
    gw = FakeGateway(replies)
    retriever = ScopedRetriever({"user-a": [passage("p1", DOC_A)]})
    deps = PrivateDeps(gw, retriever, Fields(), clock=lambda: datetime(2026, 12, 14, tzinfo=UTC))
    app = create_private_app()
    app.dependency_overrides[get_private_chat_deps] = lambda: deps
    return app, retriever, gw


def client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def post(app: Any, body: dict[str, Any], headers: dict[str, str] = H_A) -> httpx.Response:
    async with client(app) as c:
        return await c.post("/v1/private/chat", json=body, headers=headers)


async def test_answer_happy_path() -> None:
    app, retriever, gw = make_app([GENERAL, REWRITE, ANALYSIS, COMPOSE])
    r = await post(app, {"question": "Is my knee surgery covered?"})
    assert r.status_code == 200
    body = r.json()
    assert body["behaviour"] == "answer"
    assert body["answer"]["citations"][0]["document_id"] == DOC_A
    assert body["message"] and body["disclaimer"] and body["request_id"]
    assert retriever.calls == [("user-a", None)]
    # classify, rewrite, analyse, challenge pass, compose
    assert len(gw.calls) == 5


async def test_user_id_never_reaches_the_model() -> None:
    app, _, gw = make_app([GENERAL, REWRITE, ANALYSIS, COMPOSE])
    await post(app, {"question": "Is my knee surgery covered?"})
    assert gw.calls and all("user-a" not in str(c.messages) for c in gw.calls)


async def test_abstain_for_user_with_no_documents() -> None:
    app, retriever, _ = make_app([GENERAL, REWRITE])
    r = await post(app, {"question": "Is my knee surgery covered?"}, H_B)
    body = r.json()
    assert r.status_code == 200 and body["behaviour"] == "abstain" and body["answer"] is None
    assert retriever.calls[0][0] == "user-b"
    assert TEXT not in r.text and DOC_A not in r.text


async def test_refuse_behaviour() -> None:
    app, _, _ = make_app([{"intent": "approval_guarantee", "clarifying_questions": []}])
    r = await post(app, {"question": "Guarantee my claim will be approved"})
    assert r.status_code == 200 and r.json()["behaviour"] == Behaviour.refuse


async def test_foreign_and_nonexistent_document_ids_are_indistinguishable() -> None:
    app, _, _ = make_app([GENERAL, REWRITE, GENERAL, REWRITE])
    q = "Is my knee surgery covered?"
    foreign = await post(app, {"question": q, "document_ids": [DOC_A]}, H_B)  # A's doc, B asks
    missing = await post(app, {"question": q, "document_ids": ["no-such-doc"]}, H_B)
    assert foreign.status_code == missing.status_code == 200

    def shape(r: httpx.Response) -> dict[str, Any]:
        return {k: v for k, v in r.json().items() if k != "request_id"}

    assert shape(foreign) == shape(missing)
    assert shape(foreign)["behaviour"] == "abstain" and shape(foreign)["answer"] is None


async def test_document_ids_scope_the_search_and_are_deduplicated() -> None:
    app, retriever, _ = make_app([GENERAL, REWRITE, ANALYSIS, COMPOSE])
    r = await post(app, {"question": "Covered?", "document_ids": [DOC_A, DOC_A]})
    assert r.json()["behaviour"] == "answer"
    assert retriever.calls == [("user-a", [DOC_A])]


@pytest.mark.parametrize(
    "body",
    [
        {"question": ""},
        {"question": "   "},
        {"question": "x" * 2001},
        {"question": "ok", "document_ids": [f"d{i}" for i in range(11)]},
        {"question": "ok", "document_ids": ["bad id!"]},
        {"question": "ok", "document_ids": ["x" * 65]},
        {"question": "ok", "document_ids": [1]},
        {},
    ],
)
async def test_validation_errors_are_422_problem_json_without_echo(body: dict[str, Any]) -> None:
    app, retriever, _ = make_app([])
    r = await post(app, body)
    assert r.status_code == 422
    assert r.headers["content-type"].startswith("application/problem+json")
    assert "x" * 100 not in r.text and "bad id!" not in r.text
    assert not retriever.calls


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Test-User-Id": ""}, {"X-Test-User-Id": "a b"}, {"X-Test-User-Id": "x" * 65}],
)
async def test_missing_or_bad_identity_is_401(headers: dict[str, str]) -> None:
    app, retriever, _ = make_app([])
    r = await post(app, {"question": "Covered?"}, headers)
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("application/problem+json")
    assert not retriever.calls


@pytest.mark.parametrize("env_name", ["staging", "prod"])
async def test_stub_identity_refused_outside_local_and_test(
    monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    app, retriever, _ = make_app([])
    monkeypatch.setattr(docs, "get_settings", lambda: SimpleNamespace(env=env_name))
    r = await post(app, {"question": "Covered?"})
    assert r.status_code == 401 and not retriever.calls


async def test_no_user_text_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    app, _, _ = make_app([GENERAL, REWRITE, ANALYSIS, COMPOSE])
    with caplog.at_level(logging.DEBUG):
        r = await post(app, {"question": SECRET_Q, "document_ids": [DOC_A]})
    assert r.status_code == 200
    logged = " ".join(f"{rec.getMessage()} {rec.__dict__}" for rec in caplog.records)
    assert "private_chat_route" in logged
    for secret in ("zebra-quokka", "user-a", "Rs. 5,00,000", "knee surgery"):
        assert secret not in logged


async def test_flow_exception_is_503_without_detail(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def boom(**_: Any) -> Any:
        raise RuntimeError("db password hunter2 zebra-quokka")

    app, _, _ = make_app([])
    monkeypatch.setattr(pc, "answer_private_question", boom)
    r = await post(app, {"question": SECRET_Q})
    assert r.status_code == 503 and "hunter2" not in r.text and "zebra" not in r.text
    assert "hunter2" not in caplog.text


async def test_default_wiring_failure_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> PrivateDeps:
        raise RuntimeError("db password hunter2")

    monkeypatch.setattr(pc, "_build_deps", boom)
    monkeypatch.setattr(pc, "_deps_cache", [])
    r = await post(create_private_app(), {"question": "Covered?"})
    assert r.status_code == 503 and "hunter2" not in r.text


async def test_public_app_has_no_private_chat_route() -> None:
    r = await post(create_public_app(), {"question": "Covered?"})
    assert r.status_code == 404


def test_public_app_import_graph_excludes_private_chat() -> None:
    code = (
        "import sys, guidance_api.public_app; "
        "banned = ('guidance_api.private_chat', 'guidance_api.private_app', "
        "'guidance_api.documents', 'guidance_orchestration.private_chat', "
        "'guidance_orchestration.private_adapters', 'guidance_reasoning'); "
        "bad = [m for m in sys.modules if m in banned]; print(bad); sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stdout + r.stderr


def test_importing_private_app_needs_no_database_or_model() -> None:
    code = "import guidance_api.private_app, sys; sys.exit(0)"
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stderr
