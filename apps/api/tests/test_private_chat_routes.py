import asyncio
import json
import logging
import re
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from auth_helpers import FakeAuthStore, make_settings, stub_app
from guidance_api import private_chat as pc
from guidance_api.common import BUSY_MESSAGE
from guidance_api.private_app import create_private_app
from guidance_api.private_chat import get_private_chat_deps
from guidance_api.public_app import create_public_app
from guidance_domain import Behaviour, Passage, Stage
from guidance_llm import FakeGateway
from guidance_orchestration.private_chat import PrivateChatResult, PrivateDeps
from guidance_orchestration.private_passages import row_to_passage

H_A = {"X-Test-User-Id": "user-a"}
H_B = {"X-Test-User-Id": "user-b"}
DOC_A = "doc-a1"
QUOTE = "Hospitalisation expenses are payable up to the sum insured"
TEXT = QUOTE + " of Rs. 5,00,000 for inpatient treatment, including knee surgery."
SECRET_Q = "Is my knee surgery covered, zebra-quokka-secret?"
# One merged classify+rewrite call (Slice 7 O2).
MERGED = {"intent": "general_question", "query": "knee surgery cover"}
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
    app = stub_app()
    app.dependency_overrides[get_private_chat_deps] = lambda: deps
    return app, retriever, gw


def client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def post(app: Any, body: dict[str, Any], headers: dict[str, str] = H_A) -> httpx.Response:
    async with client(app) as c:
        return await c.post("/v1/private/chat", json=body, headers=headers)


async def test_answer_happy_path() -> None:
    app, retriever, gw = make_app([MERGED, ANALYSIS, COMPOSE])
    r = await post(app, {"question": "Is my knee surgery covered?"})
    assert r.status_code == 200
    body = r.json()
    assert body["behaviour"] == "answer"
    assert body["answer"]["citations"][0]["document_id"] == DOC_A
    assert body["message"] and body["disclaimer"] and body["request_id"]
    assert retriever.calls == [("user-a", None)]
    # classify+rewrite (merged), analyse, challenge pass, compose
    assert len(gw.calls) == 4


async def test_user_id_never_reaches_the_model() -> None:
    app, _, gw = make_app([MERGED, ANALYSIS, COMPOSE])
    await post(app, {"question": "Is my knee surgery covered?"})
    assert gw.calls and all("user-a" not in str(c.messages) for c in gw.calls)


async def test_abstain_for_user_with_no_documents() -> None:
    app, retriever, _ = make_app([MERGED])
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
    app, _, _ = make_app([MERGED, MERGED])
    q = "Is my knee surgery covered?"
    foreign = await post(app, {"question": q, "document_ids": [DOC_A]}, H_B)  # A's doc, B asks
    missing = await post(app, {"question": q, "document_ids": ["no-such-doc"]}, H_B)
    assert foreign.status_code == missing.status_code == 200

    def shape(r: httpx.Response) -> dict[str, Any]:
        return {k: v for k, v in r.json().items() if k != "request_id"}

    assert shape(foreign) == shape(missing)
    assert shape(foreign)["behaviour"] == "abstain" and shape(foreign)["answer"] is None


async def test_document_ids_scope_the_search_and_are_deduplicated() -> None:
    app, retriever, _ = make_app([MERGED, ANALYSIS, COMPOSE])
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


async def test_stub_identity_ignored_unless_explicitly_enabled() -> None:
    app, retriever, _ = make_app([])
    app = create_private_app(settings=make_settings(), auth_store=FakeAuthStore())
    r = await post(app, {"question": "Covered?"})
    assert r.status_code == 401 and not retriever.calls


async def test_no_user_text_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    app, _, _ = make_app([MERGED, ANALYSIS, COMPOSE])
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
    r = await post(stub_app(), {"question": "Covered?"})
    assert r.status_code == 503 and "hunter2" not in r.text


async def test_public_app_has_no_private_chat_route() -> None:
    r = await post(create_public_app(), {"question": "Covered?"})
    assert r.status_code == 404


def test_public_app_import_graph_excludes_private_chat() -> None:
    code = (
        "import sys, guidance_api.public_app; "
        "banned = ('guidance_api.private_chat', 'guidance_api.private_app', "
        "'guidance_api.documents', 'guidance_orchestration.private_chat', "
        "'guidance_orchestration.private_adapters', "
        # public chat may use the pure guidance_reasoning date rules; never the library write
        # store or any auth code
        "'guidance_db.library_store', 'guidance_auth'); "
        "bad = [m for m in sys.modules if m in banned]; print(bad); sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stdout + r.stderr


def test_importing_private_app_needs_no_database_or_model() -> None:
    code = "import guidance_api.private_app, sys; sys.exit(0)"
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert r.returncode == 0, r.stderr


# ---- Slice 7: streaming stages, busy and timeout -------------------------------------------------


def parse_sse(text: str) -> list[tuple[str, dict[str, Any]]]:
    events = []
    for block in text.strip().split("\n\n"):
        name, data = block.split("\n")
        assert name.startswith("event: ") and data.startswith("data: ")
        events.append((name[7:], json.loads(data[6:])))
    return events


async def test_stream_sends_fixed_stage_labels_then_a_final_equal_to_the_json_body() -> None:
    app, _, _ = make_app([MERGED, ANALYSIS, COMPOSE])
    q = {"question": SECRET_Q}
    async with client(app) as c:
        streamed = await c.post("/v1/private/chat?stream=1", json=q, headers=H_A)
    assert streamed.status_code == 200
    assert streamed.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(streamed.text)
    *stages, (last, final) = events
    assert last == "final" and stages and all(name == "stage" for name, _ in stages)
    labels = [d["stage"] for _, d in stages]
    assert set(labels) <= {s.value for s in Stage} and labels[0] == "classifying"
    assert all(set(d) == {"stage"} for _, d in stages)
    app2, _, _ = make_app([MERGED, ANALYSIS, COMPOSE])
    plain = await post(app2, q)

    def norm(body: dict[str, Any]) -> str:  # ids carry a random ULID per run
        text = json.dumps({k: v for k, v in body.items() if k != "request_id"}, sort_keys=True)
        text = re.sub(r"(ans|req|cit)_[0-9A-Z]{26}", r"\1_X", text)
        return re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+Z", "T", text)

    assert set(final) == set(plain.json())
    assert norm(final) == norm(plain.json())
    assert final["behaviour"] == "answer" and final["answer"]


async def test_stream_events_hold_no_document_or_question_text() -> None:
    app, _, _ = make_app([MERGED, ANALYSIS, COMPOSE])
    async with client(app) as c:
        r = await c.post("/v1/private/chat?stream=1", json={"question": SECRET_Q}, headers=H_A)
    stage_text = "".join(
        block for block in r.text.split("\n\n") if block.startswith("event: stage")
    )
    for secret in ("zebra-quokka", "knee", "Rs. 5,00,000", "user-a", DOC_A, QUOTE):
        assert secret not in stage_text


async def test_stream_only_forwards_enum_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    async def flow(**kw: Any) -> PrivateChatResult:
        kw["on_stage"]("leaked document text")  # a bad hook call must not reach the client
        kw["on_stage"](Stage.verifying)
        return PrivateChatResult(Behaviour.abstain, None, "msg")

    app, _, _ = make_app([])
    monkeypatch.setattr(pc, "answer_private_question", flow)
    async with client(app) as c:
        r = await c.post("/v1/private/chat?stream=1", json={"question": "Covered?"}, headers=H_A)
    assert [n for n, _ in parse_sse(r.text)] == ["stage", "final"]
    assert "leaked" not in r.text


async def test_no_stream_flag_means_json_and_stream_zero_too() -> None:
    app, _, _ = make_app([MERGED, ANALYSIS, COMPOSE])
    async with client(app) as c:
        r = await c.post("/v1/private/chat?stream=0", json={"question": "Covered?"}, headers=H_A)
    assert r.headers["content-type"].startswith("application/json") and r.json()["behaviour"]


async def test_stream_validation_and_identity_errors_are_plain_problem_json() -> None:
    app, _, _ = make_app([])
    async with client(app) as c:
        bad = await c.post("/v1/private/chat?stream=1", json={"question": ""}, headers=H_A)
        anon = await c.post("/v1/private/chat?stream=1", json={"question": "ok"})
    assert bad.status_code == 422 and anon.status_code == 401
    assert bad.headers["content-type"].startswith("application/problem+json")


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [("busy", 503, "gateway_busy"), ("timeout", 504, "request_timeout")],
)
async def test_busy_and_timeout_are_fixed_errors(
    monkeypatch: pytest.MonkeyPatch, failure: str, status: int, code: str
) -> None:
    async def flow(**_: Any) -> PrivateChatResult:
        return PrivateChatResult(Behaviour.abstain, None, "hunter2 zebra", failure=failure)

    app, _, _ = make_app([])
    monkeypatch.setattr(pc, "answer_private_question", flow)
    r = await post(app, {"question": SECRET_Q})
    assert r.status_code == status and r.json()["type"].endswith(code)
    assert "hunter2" not in r.text and "zebra" not in r.text
    assert r.headers.get("retry-after") == ("5" if failure == "busy" else None)
    assert r.headers["content-type"].startswith("application/problem+json")


async def test_busy_in_a_stream_is_a_fixed_error_event(monkeypatch: pytest.MonkeyPatch) -> None:
    async def flow(**kw: Any) -> PrivateChatResult:
        kw["on_stage"](Stage.classifying)
        return PrivateChatResult(Behaviour.abstain, None, "hunter2", failure="busy")

    app, _, _ = make_app([])
    monkeypatch.setattr(pc, "answer_private_question", flow)
    async with client(app) as c:
        r = await c.post("/v1/private/chat?stream=1", json={"question": "Covered?"}, headers=H_A)
    events = parse_sse(r.text)
    assert [n for n, _ in events] == ["stage", "error"] and "hunter2" not in r.text
    assert events[1][1] == {"code": "gateway_busy", "status": 503, "detail": BUSY_MESSAGE}


async def test_gateway_exception_codes_map_without_text(monkeypatch: pytest.MonkeyPatch) -> None:
    class Slow(Exception):
        code = "gateway_timeout"

    async def flow(**_: Any) -> Any:
        raise Slow("hunter2 prompt text")

    app, _, _ = make_app([])
    monkeypatch.setattr(pc, "answer_private_question", flow)
    r = await post(app, {"question": SECRET_Q})
    assert r.status_code == 504 and "hunter2" not in r.text


async def test_flow_that_never_returns_is_stopped_by_the_backstop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never(**_: Any) -> Any:
        await asyncio.sleep(60)

    app, _, _ = make_app([])
    monkeypatch.setattr(pc, "answer_private_question", never)
    monkeypatch.setattr(pc, "BACKSTOP_S", 0.05)
    r = await post(app, {"question": "Covered?"})
    assert r.status_code == 504


def test_chat_budget_is_sixty_seconds_and_openapi_lists_the_stream() -> None:
    assert pc.REQUEST_BUDGET_S == 60.0
    op = stub_app().openapi()["paths"]["/v1/private/chat"]["post"]
    assert "text/event-stream" in op["responses"]["200"]["content"]
    assert {"503", "504"} <= set(op["responses"])
