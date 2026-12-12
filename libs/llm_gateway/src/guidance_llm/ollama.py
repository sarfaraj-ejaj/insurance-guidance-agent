"""Ollama adapter. Never logs prompts or outputs: task, model, token counts, latency only."""

import asyncio
import json
import re
import time
from typing import Any

import httpx
from guidance_core.logging import get_logger

from guidance_llm.errors import GatewayError, GatewayTimeout
from guidance_llm.profile import Profile
from guidance_llm.types import Completion, Message, Task

log = get_logger("guidance_llm")

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


class _Transient(Exception):
    def __init__(self, cause: Exception) -> None:
        self.cause = cause


class OllamaGateway:
    def __init__(
        self,
        profile: Profile,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        retry_delay_s: float = 0.5,
    ) -> None:
        self._profile = profile
        self._client = client or httpx.AsyncClient(base_url=base_url)
        self._base_url = base_url.rstrip("/")
        self._retry_delay_s = retry_delay_s

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, body: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        last: Exception | None = None
        for attempt in (1, 2):
            try:
                try:
                    resp = await self._client.post(
                        f"{self._base_url}{path}", json=body, timeout=timeout_s
                    )
                except httpx.TimeoutException as exc:
                    raise _Transient(exc) from exc
                except httpx.TransportError as exc:
                    raise _Transient(exc) from exc
                if resp.status_code >= 500:
                    raise _Transient(GatewayError(f"model server error {resp.status_code}"))
                if resp.status_code >= 400:
                    raise GatewayError(f"model request rejected ({resp.status_code})")
                data = resp.json()
                if not isinstance(data, dict):
                    raise GatewayError("unexpected model response shape")
                return data
            except _Transient as t:
                last = t.cause
                if attempt == 1:
                    await asyncio.sleep(self._retry_delay_s)
        if isinstance(last, httpx.TimeoutException):
            raise GatewayTimeout(f"model call timed out after {timeout_s}s") from last
        if isinstance(last, GatewayError):
            raise last
        raise GatewayError("model server unreachable") from last

    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> Completion:
        cfg = self._profile.tasks[task]
        body: dict[str, Any] = {
            "model": cfg.model,
            "messages": [m.model_dump() for m in messages],
            "stream": False,
            # qwen3.5 emits reasoning unless told not to; harmless for other models.
            "think": cfg.think,
            "options": {"temperature": 0},
        }
        if json_schema is not None:
            body["format"] = json_schema
        start = time.perf_counter()
        data = await self._post("/api/chat", body, timeout_s or cfg.timeout_s)
        latency_ms = int((time.perf_counter() - start) * 1000)
        content = (data.get("message") or {}).get("content")
        if not isinstance(content, str):
            raise GatewayError("model response had no content")
        text = _THINK_RE.sub("", content).strip()
        parsed: dict[str, Any] | None = None
        if json_schema is not None:
            try:
                value = json.loads(text)
                parsed = value if isinstance(value, dict) else None
            except ValueError:
                parsed = None
        result = Completion(
            text=text,
            parsed=parsed,
            model=cfg.model,
            prompt_tokens=int(data.get("prompt_eval_count") or 0),
            completion_tokens=int(data.get("eval_count") or 0),
            latency_ms=latency_ms,
        )
        log.info(
            "model_call",
            extra={
                "task": task.value,
                "model": cfg.model,
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
                "latency_ms": latency_ms,
            },
        )
        return result

    async def embed(self, texts: list[str]) -> list[list[float]]:
        cfg = self._profile.embed
        start = time.perf_counter()
        data = await self._post("/api/embed", {"model": cfg.model, "input": texts}, cfg.timeout_s)
        vectors = data.get("embeddings")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise GatewayError("embedding response had wrong shape")
        log.info(
            "model_embed",
            extra={
                "model": cfg.model,
                "count": len(texts),
                "latency_ms": int((time.perf_counter() - start) * 1000),
            },
        )
        return [[float(x) for x in v] for v in vectors]
