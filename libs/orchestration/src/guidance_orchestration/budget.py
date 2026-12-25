"""Per-request time budgets and the per-call limits derived from them (Slice 7, D3).

A request has one total budget. Every model call gets ``min(task ceiling, time left)`` as its total
deadline (queue wait included, enforced by the gateway). When too little time is left the call is
not made and the flow takes its existing failure path (abstain, "not found", quoted fallback).

Nothing here sees text. Only seconds, token counts and fixed labels.
"""

import inspect
import time
from collections.abc import Callable
from typing import Any

from guidance_llm import ModelGateway, Task

CHAT_BUDGET_S = 60.0  # one coverage question
CLAIM_BUDGET_S = 120.0  # one claim checklist
MIN_CALL_S = 1.0  # less than this left: do not start a call

# Ceiling for one call, per task. A cold model load is 10 to 15 s (SLICE-7-MEASUREMENTS), a warm
# call 0.5 to 20 s, so these leave room for one load plus the capped generation.
CALL_CEILING_S: dict[Task, float] = {
    Task.CLASSIFY: 30.0,
    Task.REWRITE: 30.0,
    Task.ANALYSE: 45.0,
    Task.VERIFY: 25.0,
    Task.COMPOSE: 30.0,
}
GROUP_CEILING_S = 60.0  # one claim extraction group (up to 20 candidates)

# Output caps. Claim groups size theirs from the schema's maxItems (D2: items x ~60 tokens).
TOKENS_PER_CANDIDATE = 60
TOKEN_OVERHEAD = 120
MERGED_CLASSIFY_TOKENS = 96  # {"intent": ..., "query": ...}


def tokens_for_items(max_items: int) -> int:
    """Output cap for a JSON array of at most ``max_items`` candidates."""
    return max_items * TOKENS_PER_CANDIDATE + TOKEN_OVERHEAD


class Deadline:
    """A request's remaining time. ``clock`` is injectable for tests."""

    def __init__(self, total_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._end = clock() + total_s

    def remaining(self) -> float:
        return max(self._end - self._clock(), 0.0)

    def timeout_for(self, ceiling: float) -> float | None:
        """Seconds for the next call, or ``None`` when not enough time is left to start one."""
        left = self.remaining()
        if left < MIN_CALL_S:
            return None
        return round(min(ceiling, left), 3)


def call_kwargs(
    gateway: ModelGateway, *, timeout_s: float | None, max_tokens: int | None
) -> dict[str, Any]:
    """Only the limits that are set, and only those the gateway's ``complete`` accepts.

    The real gateways and ``FakeGateway`` accept both. Older test doubles take only ``timeout_s``;
    they simply get no cap instead of a ``TypeError``.
    """
    out: dict[str, Any] = {}
    if timeout_s is not None:
        out["timeout_s"] = timeout_s
    if max_tokens is not None and _accepts(gateway, "max_tokens"):
        out["max_tokens"] = max_tokens
    return out


def _accepts(gateway: ModelGateway, name: str) -> bool:
    try:
        params = inspect.signature(gateway.complete).parameters
    except (TypeError, ValueError):
        return True
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
