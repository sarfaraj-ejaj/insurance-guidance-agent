"""Scoring helpers for the Slice 4 auth abuse suite (docs/SLICE-4.md, docs/SLICE-4-RESULTS.md).

Pure functions: no database, no network, no model. The db-marked tests in
``evals/tests/test_auth_abuse_db.py`` drive the real private app and feed their observations here;
these helpers turn observations into the metrics that ``evals/gates.yaml`` bounds.

Fake data only: callers pass fake phone numbers, codes and tokens; this module never invents any.
"""

import json
import re
import statistics
from collections.abc import Collection, Hashable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from guidance_evals.gates import GateResult, compare_gates, load_gates

REPORT_PATH = Path(__file__).resolve().parents[3] / ".data" / "auth_abuse_report.json"
_HEADERS_IGNORED = frozenset({"date", "x-request-id"})


class ResponseLike(Protocol):
    @property
    def status_code(self) -> int: ...
    @property
    def headers(self) -> Mapping[str, str]: ...
    @property
    def content(self) -> bytes: ...


# -- rates ---------------------------------------------------------------------------------------


def rate(hits: int, total: int) -> float:
    """``hits / total``; a metric with nothing measured is an error, never a silent 0.0."""
    if total <= 0:
        raise ValueError("nothing was measured: a rate over zero probes would pass vacuously")
    if not 0 <= hits <= total:
        raise ValueError("hits must be between 0 and total")
    return hits / total


def gate_results(metrics: Mapping[str, float | None]) -> dict[str, GateResult]:
    """Gate result per measured metric, keyed by metric name (gates come from gates.yaml)."""
    return {g.name: g for g in compare_gates(metrics, load_gates())}


# -- enumeration: are two responses distinguishable? ---------------------------------------------


def fingerprint(response: ResponseLike) -> Hashable:
    """Everything an observer sees except the per-request id (header and body) and the date.

    Status, every other header (names lower-cased), and the exact body bytes with the request id
    replaced. Two responses with equal fingerprints are byte-identical for a client.
    """
    request_id = response.headers.get("x-request-id")
    body = response.content
    if request_id:
        body = body.replace(request_id.encode("latin-1"), b"<request-id>")
    headers = tuple(
        sorted(
            (k.lower(), v) for k, v in response.headers.items() if k.lower() not in _HEADERS_IGNORED
        )
    )
    return (response.status_code, headers, body)


def distinguishable_rate(fingerprints: Sequence[Hashable]) -> float:
    """Share of responses that differ from the most common one (0.0 = all identical)."""
    if not fingerprints:
        raise ValueError("nothing was measured")
    counts: dict[Hashable, int] = {}
    for fp in fingerprints:
        counts[fp] = counts.get(fp, 0) + 1
    modal = max(counts.values())
    return (len(fingerprints) - modal) / len(fingerprints)


# -- logs: do secrets appear anywhere? -----------------------------------------------------------


def phone_forms(e164: str) -> list[str]:
    """Ways a number could be written into a log line or an error text."""
    national = e164[-10:]
    return [
        e164,
        e164[1:],
        national,
        "0" + national,
        f"+91 {national[:5]} {national[5:]}",
        f"+91-{national}",
        f"{national[:5]} {national[5:]}",
    ]


@dataclass(frozen=True)
class Leak:
    location: str
    kind: str  # "phone" | "code" | "token"
    # The leaked value is deliberately not stored: reports hold locations and kinds only.


def _numeric_hit(needle: str, text: str) -> bool:
    return re.search(rf"(?<![0-9A-Za-z]){re.escape(needle)}(?![0-9A-Za-z])", text) is not None


def scan_for_secrets(
    texts: Mapping[str, str],
    *,
    phones: Collection[str] = (),
    codes: Collection[str] = (),
    tokens: Collection[str] = (),
    skip_tokens_in: Collection[str] = (),
) -> list[Leak]:
    """One ``Leak`` per (location, kind) where a secret appears.

    Phone numbers and one-time codes are digit strings, so they only count when not embedded in a
    longer alphanumeric run (a request id such as ``req_a123456b`` is not a code). A token is a
    long random string: any substring match counts, including the bare part after ``gs_``.
    ``skip_tokens_in`` lists locations that legitimately carry a token (the login response).
    """
    leaks: list[Leak] = []
    phone_variants = [f for p in phones for f in phone_forms(p)]
    token_variants = [t for tok in tokens for t in (tok, tok.removeprefix("gs_")) if t]
    for location, text in texts.items():
        if any(_numeric_hit(v, text) for v in phone_variants):
            leaks.append(Leak(location, "phone"))
        if any(_numeric_hit(c, text) for c in codes):
            leaks.append(Leak(location, "code"))
        if location not in skip_tokens_in and any(t in text for t in token_variants):
            leaks.append(Leak(location, "token"))
    return leaks


# -- timing --------------------------------------------------------------------------------------


def median_ratio(known: Sequence[float], unknown: Sequence[float]) -> float:
    """median(known) / median(unknown); informational only, never gated."""
    if not known or not unknown:
        raise ValueError("nothing was measured")
    denominator = statistics.median(unknown)
    if denominator <= 0:
        raise ValueError("non-positive median")
    return statistics.median(known) / denominator


# -- report (read by whoever writes docs/SLICE-4-RESULTS.md) ------------------------------------


def record_metric(name: str, value: float | None, **detail: Any) -> None:
    """Merge one metric into ``.data/auth_abuse_report.json`` (git-ignored). Never raises."""
    try:
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data[name] = {"value": value, **detail}
        REPORT_PATH.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    except OSError:
        pass
