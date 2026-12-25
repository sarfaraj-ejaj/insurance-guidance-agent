"""Slice 7 speed metrics, computed from a saved live report (coverage or claims).

Numbers only. The gates are the ``speed`` section of ``evals/gates.yaml``; a metric that does not
apply to the report's mode (for example claims seconds in a coverage report) is ``None``
and skipped.
"""

from __future__ import annotations

import statistics
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

SECONDS_MODES = ("coverage", "claims")


@lru_cache(maxsize=1)
def configured_budgets_ms() -> dict[str, int]:
    """Per task, the longest a call may take: its ``timeout_s`` in config/models.yaml."""
    from guidance_llm.profile import load_profile

    profile = load_profile("local")
    budgets = {str(task.value): int(cfg.timeout_s * 1000) for task, cfg in profile.tasks.items()}
    budgets["embed"] = int(profile.embed.timeout_s * 1000)
    return budgets


def _seconds(report: Mapping[str, Any]) -> list[float]:
    return [
        c["seconds"]
        for c in report.get("cases", [])
        if isinstance(c.get("seconds"), (int, float)) and not c.get("error")
    ]


def over_budget_count(calls: list[dict[str, Any]], budgets_ms: Mapping[str, int]) -> int:
    """Calls that hit their deadline (GatewayTimeout) or ran longer than their task's budget."""
    n = 0
    for c in calls:
        limit = budgets_ms.get(c["task"])
        timed_out = c.get("error") == "GatewayTimeout"
        n += timed_out or (limit is not None and c["wall_ms"] > limit)
    return n


def speed_metrics(
    report: Mapping[str, Any], budgets_ms: Mapping[str, int] | None = None
) -> dict[str, float | None]:
    """The ``speed`` gate metrics of one live report. Call-based ones need ``timing``."""
    mode = report.get("mode")
    out: dict[str, float | None] = {}
    secs = _seconds(report)
    for m in SECONDS_MODES:
        use = m == mode and bool(secs)
        out[f"speed_{m}_seconds_p50"] = round(statistics.median(secs), 2) if use else None
        out[f"speed_{m}_seconds_max"] = max(secs) if use else None
    timing = report.get("timing") or {}
    calls = timing.get("calls")
    totals = (timing.get("summary") or {}).get("totals")
    out["speed_prompt_truncated_count"] = totals["prompt_truncated_count"] if totals else None
    out["speed_output_truncated_count"] = totals["output_truncated_count"] if totals else None
    out["speed_load_ms_total"] = totals["load_ms"] if totals else None
    out["speed_over_budget_count"] = (
        over_budget_count(calls, budgets_ms or configured_budgets_ms())
        if calls is not None
        else None
    )
    return out
