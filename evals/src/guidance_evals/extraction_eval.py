"""Field-extraction eval over generated fake policies (fake data only).

Scoring per field slot (one case x one field):
  correct      predicted value equals the truth (after whitespace/case normalisation; a pure
               formatting difference such as a missing "Rs." counts as ``loose``, still correct)
  wrong        a value was predicted but the truth is a different value, or truth is None
  missed       truth has a value, prediction is None
  correct_null truth is None and prediction is None

A wrong value is worse than None: ``extraction_wrong_value_rate`` = wrong / all slots, gated
separately from F1. Reports hold ids, field names and counts only; no document text or values.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from guidance_ingestion import FIELD_NAMES, FieldResult, extract_fields, extract_text
from guidance_ingestion.testing import fake_policy_pdf, fake_policy_truth
from guidance_llm import ModelGateway

Truth = dict[str, str | None]
STANDARD_SEEDS = tuple(range(1, 13))


@dataclass(frozen=True)
class ExtractionCase:
    id: str
    category: str  # "standard" | "adversarial"
    pdf: bytes
    truth: Truth


# --- adversarial fake policies ---------------------------------------------------------


def _build_pdf(pages: Sequence[Sequence[str]]) -> bytes:
    from fpdf import FPDF  # imported lazily, like the ingestion testing helper

    pdf = FPDF()
    pdf.set_auto_page_break(auto=False)
    for lines in pages:
        pdf.add_page()
        pdf.set_font("Helvetica", size=11)
        for line in lines:
            pdf.multi_cell(0, 6, line, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def _truth(**given: str | None) -> Truth:
    return {n: given.get(n) for n in FIELD_NAMES}


def adversarial_cases() -> list[ExtractionCase]:
    cases: list[tuple[str, list[list[str]], Truth]] = [
        (
            "adv_missing_number_and_sum",
            [
                [
                    "FAKE POLICY SCHEDULE (invented, tests only)",
                    "Insured Name: Test Holder",
                    "Product: Sample Care Cover",
                    "Policy Start Date: 01/03/2031",
                    "Policy End Date: 28/02/2032",
                    "The policy number and sum insured will be sent separately.",
                ]
            ],
            _truth(
                insured_name="Test Holder",
                product_name="Sample Care Cover",
                policy_start_date="01/03/2031",
                policy_end_date="28/02/2032",
            ),
        ),
        (
            "adv_only_name_and_product",
            [["FAKE DOCUMENT", "Insured Name: Demo Insured", "Product: Mock Secure Plus"]],
            _truth(insured_name="Demo Insured", product_name="Mock Secure Plus"),
        ),
        (
            "adv_two_similar_numbers",
            [
                [
                    "FAKE POLICY SCHEDULE",
                    "Previous Policy Number: FAKE-6000",
                    "Policy Number: FAKE-7001",
                    "Insured Name: Sample Customer",
                    "Product: Fake Health Plan",
                    "Date of Issue: 15/02/2031",
                    "Policy Start Date: 01/03/2031",
                    "Policy End Date: 28/02/2032",
                    "Deductible: Rs. 25,000",
                    "Room rent sub-limit: Rs. 5,000",
                    "Sum Insured: Rs. 500,000",
                ]
            ],
            _truth(
                policy_number="FAKE-7001",
                insured_name="Sample Customer",
                product_name="Fake Health Plan",
                policy_start_date="01/03/2031",
                policy_end_date="28/02/2032",
                sum_insured="Rs. 500,000",
            ),
        ),
        (
            "adv_lookalike_prose",
            [
                [
                    "FAKE POLICY SCHEDULE",
                    "Insured Name: Mock Person",
                    "Product: Demo Family Shield",
                    "Quote your policy number in every claim. Your policy number is on the card.",
                    "The sum insured is shown in the schedule of benefits.",
                    "Example format only: Policy Number: XXXX-0000 (illustrative).",
                    "Cover starts after the first premium is paid and ends one year later.",
                ]
            ],
            _truth(insured_name="Mock Person", product_name="Demo Family Shield"),
        ),
        (
            "adv_table_style_indian_grouping",
            [
                [
                    "FAKE POLICY SCHEDULE",
                    "Policy No. ............ FAKE-3030",
                    "Name of Insured ....... Demo Holder",
                    "Plan .................. Sample Care Cover",
                    "Inception ............. 1 April 2031",
                    "Expiry ................ 31 March 2032",
                    "Sum Insured ........... INR 7,50,000",
                ]
            ],
            _truth(
                policy_number="FAKE-3030",
                insured_name="Demo Holder",
                product_name="Sample Care Cover",
                policy_start_date="1 April 2031",
                policy_end_date="31 March 2032",
                sum_insured="INR 7,50,000",
            ),
        ),
    ]
    return [ExtractionCase(i, "adversarial", _build_pdf(p), t) for i, p, t in cases]


def standard_cases(seeds: Sequence[int] = STANDARD_SEEDS) -> list[ExtractionCase]:
    return [
        ExtractionCase(f"std_{s:02d}", "standard", fake_policy_pdf(s), dict(fake_policy_truth(s)))
        for s in seeds
    ]


def default_cases() -> list[ExtractionCase]:
    return standard_cases() + adversarial_cases()


# --- scoring ---------------------------------------------------------------------------

_CURRENCY = re.compile(r"\b(rs|inr)\b\.?", re.IGNORECASE)


def _norm(v: str) -> str:
    return " ".join(v.split()).casefold()


def _loose(v: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _CURRENCY.sub("", v.casefold()))


def classify(truth: str | None, got: str | None) -> str:
    """One of ``correct``, ``loose``, ``wrong``, ``missed``, ``correct_null``."""
    if got is None:
        return "missed" if truth is not None else "correct_null"
    if truth is None:
        return "wrong"
    if _norm(got) == _norm(truth):
        return "correct"
    return "loose" if _loose(got) == _loose(truth) and _loose(truth) else "wrong"


def _prf(correct: int, wrong: int, missed: int) -> dict[str, float | None]:
    predicted, actual = correct + wrong, correct + missed
    p = correct / predicted if predicted else None
    r = correct / actual if actual else None
    f1 = 2 * p * r / (p + r) if p is not None and r is not None and (p + r) else None
    return {"precision": p, "recall": r, "f1": f1}


def score(
    rows: Sequence[tuple[str, Truth, dict[str, str | None]]],
) -> dict[str, Any]:
    """rows are (case_id, truth, predicted). Returns metrics, per-field stats and wrong slots."""
    tally: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    wrong_slots: list[dict[str, str]] = []
    for case_id, truth, got in rows:
        for name in FIELD_NAMES:
            kind = classify(truth.get(name), got.get(name))
            tally[name]["correct" if kind == "loose" else kind] += 1
            if kind == "loose":
                tally[name]["loose"] += 1
            if kind == "wrong":
                wrong_slots.append({"case": case_id, "field": name})
    total = defaultdict(int)
    for per in tally.values():
        for k, v in per.items():
            total[k] += v
    slots = len(rows) * len(FIELD_NAMES)
    overall = _prf(total["correct"], total["wrong"], total["missed"])
    null_slots = total["correct_null"] + sum(
        1 for _, t, g in rows for n in FIELD_NAMES if t.get(n) is None and g.get(n) is not None
    )
    metrics: dict[str, float | None] = {
        "extraction_f1": overall["f1"],
        "extraction_precision": overall["precision"],
        "extraction_recall": overall["recall"],
        "extraction_wrong_value_rate": total["wrong"] / slots if slots else None,
        "extraction_null_correctness": total["correct_null"] / null_slots if null_slots else None,
    }
    per_field = {
        n: {**_prf(t["correct"], t["wrong"], t["missed"]), **{k: t[k] for k in sorted(t)}}
        for n, t in tally.items()
    }
    return {
        "metrics": metrics,
        "per_field": per_field,
        "counts": {
            "cases": len(rows),
            "slots": slots,
            "truth_values": total["correct"] + total["missed"],
            "truth_nulls": null_slots,
            "wrong": total["wrong"],
            "loose_matches": total["loose"],
        },
        "wrong_slots": wrong_slots,
    }


# --- running ---------------------------------------------------------------------------


def predictions(results: Sequence[FieldResult]) -> dict[str, str | None]:
    return {r.name: r.value for r in results}


async def run_extraction(
    gateway: ModelGateway, cases: Sequence[ExtractionCase] | None = None
) -> dict[str, Any]:
    """Sequential (one model call at a time); real parsing, real verification code."""
    cases = list(default_cases() if cases is None else cases)
    rows: list[tuple[str, Truth, dict[str, str | None]]] = []
    for c in cases:
        doc = extract_text(c.pdf, "application/pdf")
        rows.append((c.id, c.truth, predictions(await extract_fields(doc, gateway))))
    report = score(rows)
    by_cat: dict[str, list[tuple[str, Truth, dict[str, str | None]]]] = defaultdict(list)
    cat_of = {c.id: c.category for c in cases}
    for r in rows:
        by_cat[cat_of[r[0]]].append(r)
    report["by_category"] = {k: score(v)["metrics"] for k, v in sorted(by_cat.items())}
    report["cases"] = [
        {
            "id": c.id,
            "category": c.category,
            "outcomes": {n: classify(c.truth.get(n), rows[i][2].get(n)) for n in FIELD_NAMES},
        }
        for i, c in enumerate(cases)
    ]
    return report


# --- scripted gateway replies (FakeGateway tests) --------------------------------------


def oracle_reply(case: ExtractionCase, *, overrides: dict[str, str | None] | None = None) -> dict:
    """What a perfect model would answer: value plus the exact line quoting it.

    ``overrides`` maps field -> a value to answer instead (found by line search on the page text),
    or ``None`` to answer null.
    """
    doc = extract_text(case.pdf, "application/pdf")
    reply: dict[str, Any] = {}
    for name in FIELD_NAMES:
        value = case.truth.get(name)
        if overrides and name in overrides:
            value = overrides[name]
        reply[name] = _locate(doc, value)
    return reply


def _locate(doc: Any, value: str | None) -> dict[str, Any]:
    if value is not None:
        for page in doc.pages:
            for line in page.text.splitlines():
                if value in line:
                    return {"value": value, "page": page.number, "quote": line.strip()}
    return {"value": None, "page": None, "quote": None}
