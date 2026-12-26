"""Slice 8 web gates: judge the JSON reports of ``apps/web/tools/check-*.mjs``.

    python -m guidance_evals.web_eval REPORT.json [REPORT.json ...] [--root REPO]

A report is ``{"tool", "metrics": {gate: count}, "checked": {gate: sample size}}``. Every gate of
the ``web`` section of ``evals/gates.yaml`` must be reported with a non-zero sample, else it is
``missing`` and the run fails: a gate nobody measured is never shown as passed. The only gates
allowed to stay ``not measured`` are in ``OPTIONAL``. The layering guard (D1) is measured here,
because it is about both sides of the Python/TypeScript boundary.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from guidance_evals.gates import compare_gates, load_gates

OPTIONAL = {"web_axe_serious_count": "axe-core is not approved, so no tool measures it"}
ISOLATION = "web_isolation_violation_count"
REPO = Path(__file__).resolve().parents[3]

# Python that must never know about the web app (tests may mention it).
_PYTHON = ("libs", "apps/api/src", "apps/worker/src")
_WEB_REF = re.compile(r"apps[/\\.]web\b")
_IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*)["']([^"']+)["']""")


@dataclass(frozen=True)
class Row:
    name: str
    status: str  # "passed", "failed", "missing" or "not measured"
    value: float | None
    threshold: float


def isolation_violations(root: Path) -> tuple[int, int]:
    """(violations, files checked): Python naming ``apps/web``, web imports leaving ``apps/web``."""
    bad = checked = 0
    for part in _PYTHON:
        for path in (root / part).rglob("*.py"):
            checked += 1
            bad += bool(_WEB_REF.search(path.read_text(encoding="utf-8")))
    web = (root / "apps" / "web").resolve()
    for path in (web / "src").rglob("*.ts"):
        checked += 1
        for spec in _IMPORT.findall(path.read_text(encoding="utf-8")):
            # Only relative specifiers can leave the folder; there are no runtime packages.
            inside = spec.startswith(".") and (path.parent / spec).resolve().is_relative_to(web)
            bad += not inside
    return bad, checked


def merge(reports: Sequence[Mapping[str, Any]]) -> tuple[dict[str, float], dict[str, int]]:
    """Worst value and total sample per gate. Every web gate is a ``max`` bound."""
    known = load_gates()["web"]
    metrics: dict[str, float] = {}
    checked: dict[str, int] = {}
    for report in reports:
        values, samples = report.get("metrics"), report.get("checked")
        if not isinstance(values, dict) or not isinstance(samples, dict):
            raise ValueError("a web report needs 'metrics' and 'checked' objects")
        for name, value in values.items():
            if name not in known:
                raise ValueError(f"unknown web gate {name!r}")
            if type(value) not in (int, float) or value < 0:
                raise ValueError(f"{name}: not a count")
            metrics[name] = max(value, metrics.get(name, 0))
            checked[name] = checked.get(name, 0) + int(samples.get(name, 0))
    return metrics, checked


def evaluate(
    metrics: Mapping[str, float], checked: Mapping[str, int], gates: Mapping[str, Mapping[str, Any]]
) -> list[Row]:
    measured = {n: v for n, v in metrics.items() if checked.get(n, 0) > 0}
    results = {r.name: r for r in compare_gates(measured, {"web": gates})}
    rows: list[Row] = []
    for name, rule in gates.items():
        r = results.get(name)
        if r is not None:
            rows.append(Row(name, "passed" if r.passed else "failed", r.value, r.threshold))
        else:
            status = "not measured" if name in OPTIONAL else "missing"
            rows.append(Row(name, status, None, rule["max"]))
    return rows


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Judge the web check reports against the gates.")
    parser.add_argument("reports", nargs="+", type=Path)
    parser.add_argument("--root", type=Path, default=REPO)
    args = parser.parse_args(argv)
    reports = [json.loads(p.read_text(encoding="utf-8")) for p in args.reports]
    bad, files = isolation_violations(args.root)
    reports.append({"tool": "web_eval", "metrics": {ISOLATION: bad}, "checked": {ISOLATION: files}})
    metrics, checked = merge(reports)
    rows = evaluate(metrics, checked, load_gates()["web"])
    for row in rows:
        if row.value is None:
            why = OPTIONAL.get(row.name, "no report measured it")
            print(f"{row.name}: {row.status} ({why})")
        else:
            print(
                f"{row.name}: {row.status} value={row.value} max={row.threshold} "
                f"checked={checked[row.name]}"
            )
    counts = {s: sum(r.status == s for r in rows) for s in ("passed", "failed", "missing")}
    skipped = sum(r.status == "not measured" for r in rows)
    print(", ".join(f"{n} {s}" for s, n in counts.items()) + f", {skipped} not measured")
    return 1 if counts["failed"] or counts["missing"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
