from enum import StrEnum
from typing import Any, Literal, Protocol

from pydantic import BaseModel


class Task(StrEnum):
    CLASSIFY = "classify"
    REWRITE = "rewrite"
    EXTRACT = "extract"
    ANALYSE = "analyse"
    COMPOSE = "compose"
    VERIFY = "verify"


class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class Completion(BaseModel):
    text: str
    parsed: dict[str, Any] | None = None
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    # Ollama's own timings in ms; None when the server did not report them.
    load_ms: int | None = None
    prompt_eval_ms: int | None = None
    eval_ms: int | None = None
    queue_wait_ms: int = 0
    truncated: Literal["none", "prompt", "output"] = "none"


class ModelGateway(Protocol):
    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion: ...

    async def embed(self, texts: list[str]) -> list[list[float]]: ...
