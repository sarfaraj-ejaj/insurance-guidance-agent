import json

import httpx
import pytest
from guidance_llm import (
    FakeGateway,
    GatewayError,
    GatewayTimeout,
    Message,
    OllamaGateway,
    Task,
    load_profile,
)

MSGS = [Message(role="user", content="hi")]


def gw(handler) -> OllamaGateway:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OllamaGateway(load_profile("local"), "http://ollama", client=client, retry_delay_s=0)


def test_profile_mapping():
    p = load_profile("local")
    assert p.tasks[Task.CLASSIFY].model == "qwen3.5:4b"
    assert p.tasks[Task.REWRITE].model == "qwen3.5:4b"
    for t in (Task.EXTRACT, Task.ANALYSE, Task.COMPOSE, Task.VERIFY):
        assert p.tasks[t].model == "llama3.1:8b"
    assert p.embed.model == "bge-m3"
    with pytest.raises(GatewayError):
        load_profile("nope")


async def test_complete_request_and_parse():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["path"] = req.url.path
        seen["body"] = json.loads(req.content)
        return httpx.Response(
            200,
            json={
                "message": {"content": '{"label": "claim"}'},
                "prompt_eval_count": 7,
                "eval_count": 3,
            },
        )

    schema = {"type": "object", "properties": {"label": {"type": "string"}}}
    c = await gw(handler).complete(Task.CLASSIFY, MSGS, json_schema=schema)
    assert seen["path"] == "/api/chat"
    assert seen["body"]["format"] == schema
    assert seen["body"]["stream"] is False
    assert seen["body"]["think"] is False
    assert seen["body"]["model"] == "qwen3.5:4b"
    assert c.parsed == {"label": "claim"}
    assert (c.prompt_tokens, c.completion_tokens, c.model) == (7, 3, "qwen3.5:4b")


async def test_no_format_without_schema_and_think_stripped():
    def handler(req: httpx.Request) -> httpx.Response:
        assert "format" not in json.loads(req.content)
        return httpx.Response(200, json={"message": {"content": "<think>x</think>answer"}})

    c = await gw(handler).complete(Task.COMPOSE, MSGS)
    assert c.text == "answer"
    assert c.parsed is None


async def test_retry_once_then_success():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"message": {"content": "ok"}})

    assert (await gw(handler).complete(Task.COMPOSE, MSGS)).text == "ok"
    assert len(calls) == 2


async def test_timeout_after_retry():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ReadTimeout("slow")

    with pytest.raises(GatewayTimeout):
        await gw(handler).complete(Task.COMPOSE, MSGS)
    assert len(calls) == 2


async def test_client_error_not_retried():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(404, json={"error": "model not found"})

    with pytest.raises(GatewayError):
        await gw(handler).complete(Task.COMPOSE, MSGS)
    assert len(calls) == 1


async def test_connect_error_is_gateway_error():
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with pytest.raises(GatewayError):
        await gw(handler).complete(Task.COMPOSE, MSGS)


async def test_embed():
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        assert req.url.path == "/api/embed"
        assert body["model"] == "bge-m3"
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2]] * len(body["input"])})

    assert await gw(handler).embed(["a", "b"]) == [[0.1, 0.2], [0.1, 0.2]]


async def test_logs_never_contain_prompt_or_output(caplog):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"content": "SECRET-OUT"}})

    caplog.set_level("DEBUG")
    await gw(handler).complete(Task.COMPOSE, [Message(role="user", content="SECRET-IN")])
    assert "SECRET" not in caplog.text
    assert "SECRET" not in "".join(str(r.__dict__) for r in caplog.records)


async def test_fake_gateway():
    f = FakeGateway(["plain", {"a": 1}, GatewayError("boom")])
    assert (await f.complete(Task.CLASSIFY, MSGS)).text == "plain"
    assert (await f.complete(Task.CLASSIFY, MSGS, json_schema={})).parsed == {"a": 1}
    with pytest.raises(GatewayError):
        await f.complete(Task.VERIFY, MSGS)
    with pytest.raises(GatewayError):
        await f.complete(Task.VERIFY, MSGS)
    assert [c.task for c in f.calls] == [Task.CLASSIFY, Task.CLASSIFY, Task.VERIFY, Task.VERIFY]
    assert len(await f.embed(["x"])) == 1
