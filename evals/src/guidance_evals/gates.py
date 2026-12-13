"""Compare measured metrics with ``evals/gates.yaml``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

DEFAULT_GATES = Path(__file__).resolve().parents[2] / "gates.yaml"


@dataclass(frozen=True)
class GateResult:
    name: str
    value: float
    bound: str  # "min" or "max"
    threshold: float
    passed: bool


def load_gates(path: Path = DEFAULT_GATES) -> dict[str, dict[str, Any]]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def compare_gates(
    metrics: Mapping[str, float | None], gates: Mapping[str, Mapping[str, Any]]
) -> list[GateResult]:
    """One result per gate whose metric was measured (value not ``None``)."""
    out: list[GateResult] = []
    for section in gates.values():
        for name, rule in section.items():
            value = metrics.get(name)
            if value is None:
                continue
            if "min" in rule:
                out.append(GateResult(name, value, "min", rule["min"], value >= rule["min"]))
            elif "max" in rule:
                out.append(GateResult(name, value, "max", rule["max"], value <= rule["max"]))
    return out
