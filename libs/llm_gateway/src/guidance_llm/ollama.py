"""Ollama adapter. Never logs prompts or outputs: task, model, token counts, latency only."""

import asyncio
import json
import re
import time
import weakref
from typing import Any

import httpx
from guidance_core.logging import get_logger

from guidance_llm.errors import GatewayBusy, GatewayError, GatewayTimeout
from guidance_llm.profile import Profile
from guidance_llm.types import Completion, Message, Task

log = get_logger("guidance_llm")

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)

# Cut a streamed reply off after this many seconds of silence between chunks.
STALL_TIMEOUT_S = 20.0
# prompt_eval_count this close to num_ctx means Ollama probably dropped the start of the prompt.
_PROMPT_TRUNCATION_RATIO = 0.98


def _ns_to_ms(value: object) -> int | None:
    """Ollama reports durations in nanoseconds; absent or malformed -> None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value // 1_000_000)


def _int(value: object) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


class _Transient(Exception):
    """Failure before any response bytes: the request most likely never started."""

    def __init__(self, cause: Exception) -> None:
        self.cause = cause


class _Gate:
    """One-GPU gate: ``size`` calls run, up to ``cap`` more wait, the rest fail fast."""

    def __init__(self, size: int, cap: int) -> None:
        self._sem = asyncio.Semaphore(size)
        self._cap = cap
        self._waiting = 0

    async def acquire(self) -> int:
        """Take a slot; returns the queue wait in ms."""
        start = time.perf_counter()
        if self._sem.locked():
            if self._waiting >= self._cap:
                raise GatewayBusy("model gateway is busy, try again in a moment")
            self._waiting += 1
            try:
                await self._sem.acquire()
            finally:
                self._waiting -= 1
        else:
            await self._sem.acquire()
        return int((time.perf_counter() - start) * 1000)

    def release(self) -> None:
        self._sem.release()


# Process-wide: shared by every gateway object, kept per event loop (a semaphore is loop-bound).
_GATES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[int, int], _Gate]]" = (
    weakref.WeakKeyDictionary()
)


def _gate(size: int, cap: int) -> _Gate:
    per_loop = _GATES.setdefault(asyncio.get_running_loop(), {})
    return per_loop.setdefault((size, cap), _Gate(size, cap))


class OllamaGateway:
    def __init__(
        self,
        profile: Profile,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        retry_delay_s: float = 0.5,
        stall_timeout_s: float = STALL_TIMEOUT_S,
    ) -> None:
        self._profile = profile
        self._client = client or httpx.AsyncClient(base_url=base_url)
        self._base_url = base_url.rstrip("/")
        self._retry_delay_s = retry_delay_s
        self._stall_timeout_s = stall_timeout_s

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _once(self, path: str, body: dict[str, Any], stream: bool) -> list[dict[str, Any]]:
        """One HTTP attempt; returns the JSON objects received (one per NDJSON line)."""
        try:
            async with self._client.stream(
                "POST", f"{self._base_url}{path}", json=body, timeout=None
            ) as resp:
                if resp.status_code >= 500:
                    raise _Transient(GatewayError(f"model server error {resp.status_code}"))
                if resp.status_code >= 400:
                    raise GatewayError(f"model request rejected ({resp.status_code})")
                chunks: list[dict[str, Any]] = []
                if not stream:
                    return [_as_dict(_loads(await resp.aread()))]
                lines = resp.aiter_lines().__aiter__()
                first = True
                while True:
                    try:
                        # Before the first byte the model may still be loading: only the total
                        # deadline applies. After that, silence means a hang.
                        if first:
                            line = await lines.__anext__()
                        else:
                            line = await asyncio.wait_for(lines.__anext__(), self._stall_timeout_s)
                    except StopAsyncIteration:
                        break
                    except TimeoutError as exc:
                        raise GatewayTimeout(
                            f"model call stalled for {self._stall_timeout_s}s"
                        ) from exc
                    first = False
                    if line.strip():
                        chunk = _as_dict(_loads(line))
                        if "error" in chunk:
                            raise GatewayError("model server reported an error")
                        chunks.append(chunk)
                return chunks
        except httpx.TimeoutException as exc:
            raise GatewayTimeout("model call timed out") from exc
        except httpx.TransportError as exc:
            raise _Transient(exc) from exc

    async def _post(
        self, path: str, body: dict[str, Any], timeout_s: float, *, stream: bool = False
    ) -> tuple[list[dict[str, Any]], int]:
        """Queue, then call. ``timeout_s`` is the total deadline, queue wait included.

        A timeout is never retried; a failure before any bytes arrive is retried once.
        Returns the received objects and the queue wait in ms.
        """
        gate = _gate(self._profile.max_concurrency, self._profile.queue_cap)
        try:
            async with asyncio.timeout(timeout_s):
                wait_ms = await gate.acquire()
                try:
                    last: Exception | None = None
                    for attempt in (1, 2):
                        try:
                            return await self._once(path, body, stream), wait_ms
                        except _Transient as t:
                            last = t.cause
                            if attempt == 1:
                                await asyncio.sleep(self._retry_delay_s)
                    if isinstance(last, GatewayError):
                        raise last
                    raise GatewayError("model server unreachable") from last
                finally:
                    gate.release()
        except TimeoutError as exc:
            raise GatewayTimeout(f"model call timed out after {timeout_s}s") from exc

    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        cfg = self._profile.tasks[task]
        num_predict = max_tokens if max_tokens is not None else cfg.num_predict
        options: dict[str, Any] = {"temperature": 0, "seed": cfg.seed}
        if num_predict is not None:
            options["num_predict"] = num_predict
        if cfg.num_ctx is not None:
            options["num_ctx"] = cfg.num_ctx
        body: dict[str, Any] = {
            "model": cfg.model,
            "messages": [m.model_dump() for m in messages],
            "stream": True,
            # qwen3.5 emits reasoning unless told not to; harmless for other models.
            "think": cfg.think,
            "options": options,
        }
        if cfg.keep_alive is not None:
            body["keep_alive"] = cfg.keep_alive
        if json_schema is not None:
            body["format"] = json_schema
        start = time.perf_counter()
        chunks, queue_wait_ms = await self._post(
            "/api/chat", body, timeout_s or cfg.timeout_s, stream=True
        )
        latency_ms = int((time.perf_counter() - start) * 1000) - queue_wait_ms
        content = "".join(
            m["content"]
            for c in chunks
            if isinstance(m := c.get("message"), dict) and isinstance(m.get("content"), str)
        )
        if not chunks or not any(isinstance(c.get("message"), dict) for c in chunks):
            raise GatewayError("model response had no content")
        # The last chunk (done: true) carries the counts and timings; fall back to the last.
        data = next((c for c in reversed(chunks) if c.get("done")), chunks[-1])
        text = _THINK_RE.sub("", content).strip()
        parsed: dict[str, Any] | None = None
        if json_schema is not None:
            try:
                value = json.loads(text)
                parsed = value if isinstance(value, dict) else None
            except ValueError:
                parsed = None
        prompt_tokens = _int(data.get("prompt_eval_count"))
        completion_tokens = _int(data.get("eval_count"))
        truncated: Any = "none"
        if cfg.num_ctx is not None and prompt_tokens >= cfg.num_ctx * _PROMPT_TRUNCATION_RATIO:
            truncated = "prompt"
        elif data.get("done_reason") == "length" or (
            num_predict is not None and completion_tokens >= num_predict
        ):
            truncated = "output"
        result = Completion(
            text=text,
            parsed=parsed,
            model=cfg.model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
            load_ms=_ns_to_ms(data.get("load_duration")),
            prompt_eval_ms=_ns_to_ms(data.get("prompt_eval_duration")),
            eval_ms=_ns_to_ms(data.get("eval_duration")),
            queue_wait_ms=queue_wait_ms,
            truncated=truncated,
        )
        log.info(
            "model_call",
            extra={
                "task": task.value,
                "model": cfg.model,
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
                "latency_ms": latency_ms,
                "load_ms": result.load_ms,
                "prompt_eval_ms": result.prompt_eval_ms,
                "eval_ms": result.eval_ms,
                "total_ms": _ns_to_ms(data.get("total_duration")),
                "queue_wait_ms": result.queue_wait_ms,
                "truncated": result.truncated,
            },
        )
        return result

    async def embed(self, texts: list[str]) -> list[list[float]]:
        cfg = self._profile.embed
        start = time.perf_counter()
        body: dict[str, Any] = {"model": cfg.model, "input": texts}
        if cfg.keep_alive is not None:
            body["keep_alive"] = cfg.keep_alive
        chunks, queue_wait_ms = await self._post("/api/embed", body, cfg.timeout_s)
        vectors = chunks[0].get("embeddings")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise GatewayError("embedding response had wrong shape")
        log.info(
            "model_embed",
            extra={
                "model": cfg.model,
                "count": len(texts),
                "latency_ms": int((time.perf_counter() - start) * 1000) - queue_wait_ms,
                "queue_wait_ms": queue_wait_ms,
            },
        )
        return [[float(x) for x in v] for v in vectors]


def _loads(raw: str | bytes) -> object:
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise GatewayError("unexpected model response shape") from exc


def _as_dict(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise GatewayError("unexpected model response shape")
    return value
