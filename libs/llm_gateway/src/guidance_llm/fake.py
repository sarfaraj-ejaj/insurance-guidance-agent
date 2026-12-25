import hashlib
import json
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from guidance_llm.errors import GatewayError
from guidance_llm.types import Completion, Message, Task


@dataclass(frozen=True)
class RecordedCall:
    task: Task
    messages: list[Message]
    json_schema: dict[str, Any] | None
    timeout_s: float | None
    max_tokens: int | None = None


class FakeGateway:
    """Scripted gateway for other packages' tests. Replies are consumed in order.

    A reply is a ``str`` (text), a ``dict`` (returned as JSON text and ``parsed``) or an
    ``Exception`` (raised). With no reply left, ``complete`` raises ``GatewayError``.
    """

    def __init__(self, replies: Sequence[str | dict[str, Any] | Exception] = (), dim: int = 8):
        self._replies = deque(replies)
        self._dim = dim
        self.calls: list[RecordedCall] = []
        self.embed_calls: list[list[str]] = []

    def add_reply(self, reply: str | dict[str, Any] | Exception) -> None:
        self._replies.append(reply)

    async def complete(
        self,
        task: Task,
        messages: list[Message],
        *,
        json_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        self.calls.append(RecordedCall(task, list(messages), json_schema, timeout_s, max_tokens))
        if not self._replies:
            raise GatewayError("FakeGateway has no scripted reply left")
        reply = self._replies.popleft()
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, dict):
            return Completion(text=json.dumps(reply), parsed=reply, model="fake")
        parsed = None
        if json_schema is not None:
            try:
                value = json.loads(reply)
                parsed = value if isinstance(value, dict) else None
            except ValueError:
                parsed = None
        return Completion(text=reply, parsed=parsed, model="fake")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls.append(list(texts))
        out: list[list[float]] = []
        for t in texts:
            digest = hashlib.sha256(t.encode()).digest()
            out.append([b / 255 for b in digest[: self._dim]])
        return out
