import asyncio
import json

import httpx
import pytest
from guidance_llm import (
    Completion,
    FakeGateway,
    GatewayBusy,
    GatewayError,
    GatewayTimeout,
    Message,
    OllamaGateway,
    Task,
    load_profile,
)
from guidance_llm.profile import EmbedConfig, Profile, TaskConfig

MSGS = [Message(role="user", content="hi")]


def _task(model: str, num_predict: int, num_ctx: int) -> TaskConfig:
    return TaskConfig(
        model=model, num_predict=num_predict, num_ctx=num_ctx, keep_alive="30m", seed=0
    )


# Independent of config/models.yaml so tuning that file never breaks these tests.
TEST_PROFILE = Profile(
    name="test",
    tasks={
        Task.CLASSIFY: _task("small-model", 64, 4096),
        Task.REWRITE: _task("small-model", 64, 4096),
        Task.EXTRACT: _task("big-model", 500, 8192),
        Task.ANALYSE: _task("big-model", 700, 8192),
        Task.COMPOSE: _task("big-model", 500, 4096),
        Task.VERIFY: _task("big-model", 200, 4096),
    },
    embed=EmbedConfig(model="embed-model", keep_alive="30m"),
)


def gw(handler) -> OllamaGateway:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OllamaGateway(TEST_PROFILE, "http://ollama", client=client, retry_delay_s=0)


def test_profile_mapping():
    p = load_profile("local")
    # Shipped config (Slice 7 D5): one resident chat model.
    for t in Task:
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
    assert seen["body"]["stream"] is True
    assert seen["body"]["think"] is False
    assert seen["body"]["model"] == "small-model"
    assert c.parsed == {"label": "claim"}
    assert (c.prompt_tokens, c.completion_tokens, c.model) == (7, 3, "small-model")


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


async def test_timeout_is_not_retried():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ReadTimeout("slow")

    with pytest.raises(GatewayTimeout):
        await gw(handler).complete(Task.COMPOSE, MSGS)
    assert len(calls) == 1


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
        assert body["model"] == "embed-model"
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2]] * len(body["input"])})

    assert await gw(handler).embed(["a", "b"]) == [[0.1, 0.2], [0.1, 0.2]]


async def test_logs_never_contain_prompt_or_output(caplog):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"content": "SECRET-OUT"}})

    caplog.set_level("DEBUG")
    await gw(handler).complete(Task.COMPOSE, [Message(role="user", content="SECRET-IN")])
    assert "SECRET" not in caplog.text
    assert "SECRET" not in "".join(str(r.__dict__) for r in caplog.records)


async def test_timing_fields_from_ollama_ns_to_ms(caplog):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "message": {"content": "SECRET-OUT"},
                "load_duration": 13_400_000_000,
                "prompt_eval_duration": 250_000_000,
                "eval_duration": 1_500_000_000,
                "total_duration": 15_200_000_000,
                "prompt_eval_count": 11,
                "eval_count": 5,
            },
        )

    caplog.set_level("INFO")
    c = await gw(handler).complete(Task.COMPOSE, MSGS)
    assert (c.load_ms, c.prompt_eval_ms, c.eval_ms) == (13400, 250, 1500)
    assert (c.queue_wait_ms, c.truncated) == (0, "none")
    rec = next(r for r in caplog.records if r.getMessage() == "model_call")
    assert (rec.load_ms, rec.prompt_eval_ms, rec.eval_ms) == (13400, 250, 1500)  # type: ignore[attr-defined]
    assert rec.queue_wait_ms == 0  # type: ignore[attr-defined]
    assert rec.total_ms == 15200  # type: ignore[attr-defined]
    assert "SECRET" not in "".join(str(r.__dict__) for r in caplog.records)


async def test_timing_fields_none_when_absent():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"content": "x"}})

    c = await gw(handler).complete(Task.COMPOSE, MSGS)
    assert (c.load_ms, c.prompt_eval_ms, c.eval_ms) == (None, None, None)


async def test_fake_gateway_completion_defaults():
    c = await FakeGateway(["x"]).complete(Task.CLASSIFY, MSGS)
    assert (c.load_ms, c.prompt_eval_ms, c.eval_ms) == (None, None, None)
    assert (c.queue_wait_ms, c.truncated) == (0, "none")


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


# --- Slice 7 / G2 ---------------------------------------------------------------------------


def ndjson(*objs: dict) -> bytes:
    return b"".join(json.dumps(o).encode() + b"\n" for o in objs)


def done(**kw) -> dict:
    return {"message": {"content": ""}, "done": True, **kw}


async def test_options_in_request_body_as_configured():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, content=ndjson({"message": {"content": "ok"}}, done()))

    g = gw(handler)
    await g.complete(Task.CLASSIFY, MSGS)
    b = seen["body"]
    assert b["options"] == {"temperature": 0, "seed": 0, "num_predict": 64, "num_ctx": 4096}
    assert b["keep_alive"] == "30m"
    await g.complete(Task.ANALYSE, MSGS, max_tokens=1400)
    assert seen["body"]["options"]["num_predict"] == 1400
    assert seen["body"]["options"]["num_ctx"] == 8192


async def test_streamed_chunks_joined_into_one_completion():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=ndjson(
                {"message": {"content": '{"a":'}},
                {"message": {"content": " 1}"}},
                done(prompt_eval_count=9, eval_count=4, eval_duration=2_000_000_000),
            ),
        )

    c = await gw(handler).complete(Task.CLASSIFY, MSGS, json_schema={"type": "object"})
    assert c.parsed == {"a": 1}
    assert (c.prompt_tokens, c.completion_tokens, c.eval_ms) == (9, 4, 2000)


async def test_transport_error_retried_once_then_succeeds():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("reset")
        return httpx.Response(200, content=ndjson({"message": {"content": "ok"}}, done()))

    assert (await gw(handler).complete(Task.COMPOSE, MSGS)).text == "ok"
    assert len(calls) == 2


async def test_transport_error_twice_fails_after_two_calls():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("down")

    with pytest.raises(GatewayError):
        await gw(handler).complete(Task.COMPOSE, MSGS)
    assert len(calls) == 2


class _Slow(httpx.AsyncByteStream):
    """First chunk at once, then silence for ``gap`` seconds."""

    def __init__(self, gap: float) -> None:
        self.gap = gap

    async def __aiter__(self):
        yield ndjson({"message": {"content": "a"}})
        await asyncio.sleep(self.gap)
        yield ndjson({"message": {"content": "b"}}, done())


async def test_stall_timeout_fires_without_retry():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, stream=_Slow(5))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    g = OllamaGateway(
        TEST_PROFILE, "http://ollama", client=client, retry_delay_s=0, stall_timeout_s=0.05
    )
    with pytest.raises(GatewayTimeout):
        await g.complete(Task.COMPOSE, MSGS)
    assert len(calls) == 1


async def test_total_deadline_includes_streaming_and_is_not_retried():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, stream=_Slow(5))

    with pytest.raises(GatewayTimeout):
        await gw(handler).complete(Task.COMPOSE, MSGS, timeout_s=0.1)
    assert len(calls) == 1


async def test_truncation_prompt_and_output():
    state = {}

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=ndjson({"message": {"content": "x"}}, done(**state)))

    g = gw(handler)
    state.update(prompt_eval_count=4020, eval_count=3)
    assert (await g.complete(Task.CLASSIFY, MSGS)).truncated == "prompt"
    state.update(prompt_eval_count=1000, eval_count=64)
    assert (await g.complete(Task.CLASSIFY, MSGS)).truncated == "output"
    state.update(prompt_eval_count=1000, eval_count=5, done_reason="length")
    assert (await g.complete(Task.CLASSIFY, MSGS)).truncated == "output"
    state.update(prompt_eval_count=1000, eval_count=5, done_reason="stop")
    assert (await g.complete(Task.CLASSIFY, MSGS)).truncated == "none"


async def test_queue_cap_busy_and_wait_measured():
    running = 0
    peak = 0

    async def slow_handler(req: httpx.Request) -> httpx.Response:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        return httpx.Response(200, content=ndjson({"message": {"content": "ok"}}, done()))

    client = httpx.AsyncClient(transport=httpx.MockTransport(slow_handler))
    g = OllamaGateway(TEST_PROFILE, "http://ollama", client=client, retry_delay_s=0)
    results = await asyncio.gather(
        *(g.complete(Task.COMPOSE, MSGS) for _ in range(10)), return_exceptions=True
    )
    ok = [r for r in results if isinstance(r, Completion)]
    busy = [r for r in results if isinstance(r, GatewayBusy)]
    assert len(ok) == 5 and len(busy) == 5  # 1 running + queue_cap 4
    assert peak == 1
    assert busy[0].code == "gateway_busy" and busy[0].status == 503
    assert max(c.queue_wait_ms for c in ok) > 0
    assert min(c.queue_wait_ms for c in ok) == 0


async def test_deadline_counts_queue_wait():
    async def slow_handler(req: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.3)
        return httpx.Response(200, content=ndjson({"message": {"content": "ok"}}, done()))

    client = httpx.AsyncClient(transport=httpx.MockTransport(slow_handler))
    g = OllamaGateway(TEST_PROFILE, "http://ollama", client=client, retry_delay_s=0)
    first = asyncio.create_task(g.complete(Task.COMPOSE, MSGS))
    await asyncio.sleep(0.02)
    with pytest.raises(GatewayTimeout):
        await g.complete(Task.COMPOSE, MSGS, timeout_s=0.1)  # times out while queued
    assert (await first).text == "ok"
    # the timed-out waiter released its place: a later call is served
    assert (await g.complete(Task.COMPOSE, MSGS)).text == "ok"


async def test_logs_have_no_text_while_streaming(caplog):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=ndjson({"message": {"content": "SECRET-OUT"}}, done()))

    caplog.set_level("DEBUG")
    await gw(handler).complete(Task.COMPOSE, [Message(role="user", content="SECRET-IN")])
    assert "SECRET" not in "".join(str(r.__dict__) for r in caplog.records)


async def test_fake_gateway_accepts_new_arguments():
    f = FakeGateway(["x"])
    await f.complete(Task.CLASSIFY, MSGS, timeout_s=5, max_tokens=10)
    assert f.calls[0].max_tokens == 10


def test_profile_config_defaults():
    p = load_profile("local")
    assert (p.max_concurrency, p.queue_cap) == (1, 4)
    for t in Task:
        assert p.tasks[t].keep_alive == "30m" and p.tasks[t].seed == 0
    assert [p.tasks[t].num_predict for t in (Task.CLASSIFY, Task.VERIFY, Task.ANALYSE)] == [
        120,
        200,
        700,
    ]


def test_shipped_config_same_model_same_num_ctx():
    """Ollama reloads a model (10 to 25 s) when num_ctx changes between calls."""
    p = load_profile("local")
    by_model: dict[str, set[int | None]] = {}
    for cfg in p.tasks.values():
        by_model.setdefault(cfg.model, set()).add(cfg.num_ctx)
    for model, ctxs in by_model.items():
        assert len(ctxs) == 1, f"{model} has differing num_ctx across tasks: {ctxs}"
