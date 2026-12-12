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


class ModelGateway(Protocol):
    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> Completion: ...

    async def embed(self, texts: list[str]) -> list[list[float]]: ...
