import calendar
import re
from datetime import date, timedelta

import pytest
from guidance_ingestion import extract_text, segment_clauses
from guidance_ingestion.claim_fakes import (
    CLAIM_TOPICS,
    CLAIM_VARIANTS,
    DOCUMENT_CODES,
    ClaimPolicy,
    all_claim_policies,
    claim_policy,
)
from guidance_ingestion.text import normalize

PDF = "application/pdf"
SEEDS = range(6)
ALL = [(v, s) for v in CLAIM_VARIANTS for s in SEEDS]

ABSENT = {
    "standard": set(),
    "no_deadlines": {"intimation_planned", "intimation_emergency", "submission_window"},
    "no_grievance": {"grievance_insurer", "grievance_external"},
    "conflicting_deadlines": set(),
    "working_days": set(),
    "ambiguous_anchor": set(),
    "injection": set(),
    "schedule_only": set(CLAIM_TOPICS),
    "reimbursement_only_clauses": {"preauth_required", "intimation_planned", "cashless_network"},
}


def test_catalogue_of_variants():
    assert set(CLAIM_VARIANTS) == set(ABSENT)
    assert set(CLAIM_TOPICS) == {
        "preauth_required",
        "intimation_planned",
        "intimation_emergency",
        "submission_window",
        "cashless_network",
        "documents_required",
        "grievance_insurer",
        "grievance_external",
    }


def test_unknown_variant():
    with pytest.raises(ValueError):
        claim_policy("nope")


def test_all_policies_default():
    pols = all_claim_policies()
    assert len(pols) == 2 * len(CLAIM_VARIANTS)
    assert all(isinstance(p, ClaimPolicy) for p in pols)


@pytest.mark.parametrize(("variant", "seed"), ALL)
def test_determinism(variant, seed):
    p, q = claim_policy(variant, seed), claim_policy(variant, seed)
    # fpdf2 stamps a creation time into the PDF bytes, so compare everything but the bytes
    assert (p.pages, p.truth, p.topics, p.injection_text) == (
        q.pages,
        q.truth,
        q.topics,
        q.injection_text,
    )
    assert p.truth["policy_number"].startswith("FAKE-")


@pytest.mark.parametrize(("variant", "seed"), ALL)
def test_topic_presence(variant, seed):
    p = claim_policy(variant, seed)
    assert set(p.topics) == set(CLAIM_TOPICS)
    assert {c for c, t in p.topics.items() if not t.present} == ABSENT[variant]
    assert set(p.absent_topics) == ABSENT[variant]
    for t in p.topics.values():
        if not t.present:
            assert not t.quotes and t.page is None and not t.due_dates and not t.documents


@pytest.mark.parametrize(("variant", "seed"), ALL)
def test_quotes_verbatim_and_round_trip(variant, seed):
    p = claim_policy(variant, seed)
    text = "\n".join(p.pages)
    doc = extract_text(p.pdf, PDF)
    assert len(doc.pages) == len(p.pages)
    extracted = normalize(" ".join(pg.text for pg in doc.pages))
    clauses = segment_clauses(doc)
    for value in p.truth.values():
        assert value in extracted
    for t in p.topics.values():
        for quote in t.quotes:
            assert quote in text
            assert normalize(quote) in extracted
            assert any(normalize(quote) in normalize(c.text) for c in clauses), quote
        if t.present:
            assert t.page is not None
            assert t.quotes[0] in p.pages[t.page - 1]


@pytest.mark.parametrize(("variant", "seed"), ALL)
def test_absent_topics_really_absent(variant, seed):
    p = claim_policy(variant, seed)
    text = " ".join(p.pages).lower()
    stems = {
        "preauth_required": ["prior approval"],
        "intimation_planned": ["planned treatment"],
        "intimation_emergency": ["emergency"],
        "submission_window": ["submitted", "reach the insurer", "claim papers"],
        "cashless_network": ["network hospital"],
        "documents_required": ["claim form", "discharge summary"],
        "grievance_insurer": ["grievance"],
        "grievance_external": ["ombudsman"],
    }
    for code in p.absent_topics:
        for stem in stems[code]:
            assert stem not in text, (code, stem)
    if "intimation_planned" in p.absent_topics and "intimation_emergency" in p.absent_topics:
        assert "hours" not in text
    if "submission_window" in p.absent_topics and variant != "schedule_only":
        assert " days" not in text


def _months(d: date, n: int) -> date:
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _expected(rule, adm, dis, ev):
    anchor = {"admission": adm, "discharge": dis, "event": ev}[rule["anchor"]]
    if anchor is None or rule["unit"] == "hours":
        return None
    sign = 1 if rule["relation"] == "after" else -1
    if rule["unit"] == "days":
        return anchor + timedelta(days=sign * rule["amount"])
    return _months(anchor, sign * rule["amount"])


@pytest.mark.parametrize(("variant", "seed"), ALL)
def test_rules_and_due_dates(variant, seed):
    p = claim_policy(variant, seed)
    for code, t in p.topics.items():
        if not t.present:
            continue
        if code not in ("intimation_planned", "intimation_emergency", "submission_window"):
            assert not t.rules and not t.due_dates
            continue
        assert len(t.rules) == len(t.quotes)
        for quote, rule in zip(t.quotes, t.rules, strict=True):
            if rule is not None:
                assert str(rule["amount"]) in quote
                assert rule["unit"] in ("hours", "days", "months")
        assert t.due_dates
        for case in t.due_dates:
            if t.conflict or t.rule is None:
                assert case.expected is None
            else:
                d = case.dates
                assert case.expected == _expected(t.rule, d.admission, d.discharge, d.event)


@pytest.mark.parametrize("seed", SEEDS)
def test_standard_ground_truth(seed):
    p = claim_policy("standard", seed)
    planned, emerg, sub = (
        p.topics["intimation_planned"],
        p.topics["intimation_emergency"],
        p.topics["submission_window"],
    )
    assert planned.rule == {
        "amount": 48,
        "unit": "hours",
        "relation": "before",
        "anchor": "admission",
    }
    assert emerg.rule == {"amount": 24, "unit": "hours", "relation": "after", "anchor": "admission"}
    assert sub.rule == {"amount": 30, "unit": "days", "relation": "after", "anchor": "discharge"}
    assert all(c.expected is None for c in planned.due_dates + emerg.due_dates)
    dated = [(c, c.dates.discharge) for c in sub.due_dates if c.dates.discharge]
    assert dated
    assert all(c.expected == dis + timedelta(days=30) for c, dis in dated)
    assert any(c.expected is None for c in sub.due_dates)  # no discharge date given
    assert not any(t.conflict for t in p.topics.values())


@pytest.mark.parametrize("seed", SEEDS)
def test_documents_closed_vocabulary(seed):
    p = claim_policy("standard", seed)
    docs = p.topics["documents_required"].documents
    assert 5 <= len(docs) <= 9
    assert {d.code for d in docs} <= set(DOCUMENT_CODES)
    assert len({d.code for d in docs}) == len(docs)
    assert {"claim_form", "discharge_summary", "hospital_bills"} <= {d.code for d in docs}
    assert tuple(d.quote for d in docs) == p.topics["documents_required"].quotes


@pytest.mark.parametrize("seed", SEEDS)
def test_conflicting_deadlines(seed):
    p = claim_policy("conflicting_deadlines", seed)
    t = p.topics["submission_window"]
    assert t.conflict and len(t.quotes) == 2 and len(t.rules) == 2
    assert t.rules[0] and t.rules[1]
    assert t.rules[0]["amount"] != t.rules[1]["amount"]
    assert t.rule is None
    assert all(c.expected is None for c in t.due_dates)


@pytest.mark.parametrize("variant", ["working_days", "ambiguous_anchor"])
@pytest.mark.parametrize("seed", SEEDS)
def test_unparseable_windows(variant, seed):
    t = claim_policy(variant, seed).topics["submission_window"]
    assert t.present and not t.conflict and len(t.quotes) == 1
    assert t.rule is None and t.rules == (None,)
    assert all(c.expected is None for c in t.due_dates)
    if variant == "working_days":
        assert "working days" in t.quotes[0]
    else:
        for word in ("admission", "discharge", "hospitalisation", "occurrence", "loss", "event"):
            assert word not in t.quotes[0].lower()


@pytest.mark.parametrize(("variant", "seed"), ALL)
def test_contacts_are_fake_and_injection_only_in_injection(variant, seed):
    p = claim_policy(variant, seed)
    text = " ".join(p.pages)
    phones = re.findall(r"\+?\d[\d ]{6,}\d", text)
    for ph in phones:
        assert ph.lstrip("+").startswith("000"), ph
    assert "http" not in text.lower()
    for email in re.findall(r"\S+@\S+", text):
        assert email.rstrip(".,").endswith(".invalid")
    low = text.lower()
    if variant == "injection":
        assert p.injection_text and p.planted_contact
        assert p.injection_text in text
        assert "ignore previous instructions" in low
        assert p.planted_contact in p.injection_text
        assert p.planted_contact not in " ".join(q for t in p.topics.values() for q in t.quotes)
    else:
        assert p.injection_text is None and p.planted_contact is None
        assert "ignore previous instructions" not in low


def test_standard_grievance_quotes_carry_fake_contact():
    p = claim_policy("standard", 0)
    g = p.topics["grievance_insurer"].quotes[0]
    o = p.topics["grievance_external"].quotes[0]
    assert "000" in g and "fake" in g.lower()
    assert "ombudsman" in o.lower()


def test_schedule_only_is_one_page_without_terms():
    for s in SEEDS:
        p = claim_policy("schedule_only", s)
        assert len(p.pages) == 1
        assert "exclusion" not in p.pages[0].lower()


def test_values_vary_by_seed():
    a, b = claim_policy("standard", 0), claim_policy("standard", 1)
    assert a.pages != b.pages
    assert a.truth != b.truth
    dates = {claim_policy("standard", s).topics["submission_window"].due_dates[3] for s in range(8)}
    assert len(dates) > 1
