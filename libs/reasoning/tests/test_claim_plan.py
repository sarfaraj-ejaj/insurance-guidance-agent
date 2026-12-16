# ruff: noqa: E501
import re
from datetime import date

import pytest
from guidance_domain import Basis, ClaimType, ItemCategory, Passage, SourceType
from guidance_reasoning import (
    CATALOGUE_VERSION,
    Candidate,
    ClaimDates,
    GeneralHit,
    VerifiedEvidence,
    build_plan,
    due_dates_for,
    parse_candidates,
    render,
    topics_for,
    verify_candidates,
)
from guidance_reasoning import claim_wording as w

SUB = "Claims must be submitted within 30 days from the date of discharge."
PRE = "Inform the insurer 48 hours before the planned admission."
EMG = "Inform the insurer within 24 hours of emergency hospitalisation."
GRIEF = "Write to the Grievance Officer if you have a complaint about the claim."
OMB = "You may approach the Insurance Ombudsman if the grievance is not resolved."
DOCS = "Please submit the claim form, the discharge summary and the final hospital bill."


def P(pid: str, text: str, page: int = 1, doc: str = "doc_1") -> Passage:
    return Passage(
        id=pid, source_id=doc, title="Your uploaded document", section=f"page {page}",
        text=text, source_type=SourceType.user_policy,
    )  # fmt: skip


PASSAGES = [
    P("p1", f"General. {SUB} Other text."),
    P("p2", f"{PRE} {EMG}", page=2),
    P("p3", f"{GRIEF} {OMB}", page=3),
    P("p4", DOCS, page=4),
]


def ev(
    topic: str, quote: str, code: str | None = None, pid: str = "p1", page: int = 1
) -> VerifiedEvidence:
    return VerifiedEvidence(
        topic_code=topic, code=code, passage_id=pid, document_id="doc_1", page=page, quote=quote
    )


# ---- verify_candidates ----


def test_verbatim_quote_kept_with_page_and_document() -> None:
    out = verify_candidates(
        [Candidate(topic_code="submission_window", passage_id="p1", quote=SUB)], PASSAGES
    )
    assert len(out) == 1
    assert (out[0].document_id, out[0].page, out[0].passage_id) == ("doc_1", 1, "p1")


def test_whitespace_and_case_differences_ok() -> None:
    q = "claims must be   SUBMITTED within 30 days\nfrom the date of discharge."
    assert verify_candidates(
        [Candidate(topic_code="submission_window", passage_id="p1", quote=q)], PASSAGES
    )


def test_partial_quote_ok_but_invented_dropped() -> None:
    ok = Candidate(
        topic_code="submission_window",
        passage_id="p1",
        quote="submitted within 30 days from the date",
    )
    bad = Candidate(
        topic_code="submission_window",
        passage_id="p1",
        quote="submitted within 60 days from the date",
    )
    assert len(verify_candidates([ok, bad], PASSAGES)) == 1


def test_wrong_passage_id_repaired_when_unique() -> None:
    out = verify_candidates(
        [Candidate(topic_code="submission_window", passage_id="nope", quote=SUB)], PASSAGES
    )
    assert out[0].passage_id == "p1"
    out = verify_candidates(
        [Candidate(topic_code="submission_window", passage_id="p3", quote=SUB)], PASSAGES
    )
    assert out[0].passage_id == "p1" and out[0].page == 1


def test_quote_in_two_passages_with_wrong_id_dropped() -> None:
    ps = [P("a", SUB), P("b", SUB, page=2)]
    assert (
        verify_candidates(
            [Candidate(topic_code="submission_window", passage_id="zzz", quote=SUB)], ps
        )
        == []
    )


def test_off_topic_quote_dropped() -> None:
    ps = [P("a", "The premium is payable yearly in advance of renewal.")]
    c = Candidate(
        topic_code="grievance_insurer",
        passage_id="a",
        quote="The premium is payable yearly in advance",
    )
    assert verify_candidates([c], ps) == []


def test_unknown_topic_and_short_quote_dropped() -> None:
    assert (
        verify_candidates([Candidate(topic_code="x", passage_id="p1", quote=SUB)], PASSAGES) == []
    )
    assert (
        verify_candidates(
            [Candidate(topic_code="submission_window", passage_id="p1", quote="submit")], PASSAGES
        )
        == []
    )


def test_nonce_fence_text_dropped() -> None:
    ps = [P("a", "=====UNTRUSTED_DOCUMENT_abc submit the claim within 30 days of discharge")]
    q = "=====UNTRUSTED_DOCUMENT_abc submit the claim within 30 days"
    assert (
        verify_candidates([Candidate(topic_code="submission_window", passage_id="a", quote=q)], ps)
        == []
    )


def test_document_codes_closed_vocabulary_and_keywords() -> None:
    def c(code: str | None, q: str = "the discharge summary") -> Candidate:
        return Candidate(topic_code="documents_required", passage_id="p4", quote=q, code=code)

    assert [e.code for e in verify_candidates([c("discharge_summary")], PASSAGES)] == [
        "discharge_summary"
    ]
    assert verify_candidates([c("made_up_code")], PASSAGES) == []
    assert verify_candidates([c(None)], PASSAGES) == []
    assert verify_candidates([c("bank_details")], PASSAGES) == []  # quote has no bank keyword


def test_duplicate_quotes_collapse() -> None:
    c = Candidate(topic_code="submission_window", passage_id="p1", quote=SUB)
    assert (
        len(verify_candidates([c, c, c.model_copy(update={"quote": SUB.upper()})], PASSAGES)) == 1
    )


def test_candidate_ignores_extra_model_fields() -> None:
    got = parse_candidates({"candidates": [
        {"topic_code": "submission_window", "passage_id": "p1", "quote": SUB, "days": 999, "label": "Pay now"},
        {"topic_code": 5}, "junk",
    ]})  # fmt: skip
    assert len(got) == 1 and not hasattr(got[0], "days")
    assert parse_candidates("x") == [] and parse_candidates({"candidates": 3}) == []


# ---- build_plan ----

DATES = ClaimDates(discharge=date(2027, 1, 1), admission=date(2027, 3, 1))


def by_code(items):  # type: ignore[no-untyped-def]
    return {i.item_code: i for i in items}


def test_empty_evidence_every_topic_not_found() -> None:
    for ct in ClaimType:
        items = build_plan(ct, [], [], DATES)
        assert [i.item_code for i in items] == [t.code for t in topics_for(ct)]
        assert all(
            not i.found and i.basis is None and i.citation is None and i.due_date is None
            for i in items
        )


def test_ordering_categories() -> None:
    items = build_plan(ClaimType.cashless, [], [], DATES)
    order = [i.category for i in items]
    assert order == sorted(order, key=list(ItemCategory).index)
    assert (
        items[0].category is ItemCategory.deadline and items[-1].category is ItemCategory.escalation
    )


def test_reimbursement_has_submission_not_preauth() -> None:
    codes = {t.code for t in topics_for(ClaimType.reimbursement)}
    assert "submission_window" in codes and "preauth_required" not in codes
    assert "submission_window" not in {t.code for t in topics_for(ClaimType.cashless)}
    assert CATALOGUE_VERSION


def test_due_date_from_user_date_only() -> None:
    items = by_code(build_plan(ClaimType.reimbursement, [ev("submission_window", SUB)], [], DATES))
    it = items["submission_window"]
    assert it.due_date == date(2027, 1, 31) and it.rule == {
        "amount": 30,
        "unit": "days",
        "relation": "after",
        "anchor": "discharge",
    }
    none = by_code(
        build_plan(ClaimType.reimbursement, [ev("submission_window", SUB)], [], ClaimDates())
    )
    assert none["submission_window"].due_date is None and none["submission_window"].rule is not None


def test_hours_rule_no_date_and_wrong_anchor_no_rule() -> None:
    items = by_code(build_plan(ClaimType.cashless, [ev("intimation_planned", PRE)], [], DATES))
    assert (
        items["intimation_planned"].rule is not None
        and items["intimation_planned"].due_date is None
    )
    # planned intimation must be "before"; an "after" clause is not turned into a rule
    wrong = by_code(build_plan(ClaimType.cashless, [ev("intimation_planned", EMG)], [], DATES))
    assert wrong["intimation_planned"].rule is None
    # submission window anchored on admission is refused
    q = "Submit within 30 days of admission."
    off = by_code(build_plan(ClaimType.reimbursement, [ev("submission_window", q)], [], DATES))
    assert off["submission_window"].rule is None and off["submission_window"].due_date is None


def test_conflicting_deadlines_both_quotes_no_date() -> None:
    q2 = "Claims must be submitted within 15 days from the date of discharge."
    items = by_code(
        build_plan(
            ClaimType.reimbursement,
            [ev("submission_window", SUB), ev("submission_window", q2)],
            [],
            DATES,
        )
    )
    it = items["submission_window"]
    assert it.conflict and it.found and it.due_date is None and it.rule is None
    assert it.citation is not None and SUB in it.citation.quote and q2 in it.citation.quote


def test_same_rule_twice_is_not_a_conflict() -> None:
    q2 = "Submit the claim within thirty days of discharge."
    it = by_code(
        build_plan(
            ClaimType.reimbursement,
            [ev("submission_window", SUB), ev("submission_window", q2)],
            [],
            DATES,
        )
    )["submission_window"]
    assert (
        not it.conflict
        and it.due_date == date(2027, 1, 31)
        and it.citation
        and it.citation.quote == SUB
    )


def test_unparsable_deadline_keeps_quote_without_rule() -> None:
    q = "Submit within 30 working days of discharge."
    it = by_code(build_plan(ClaimType.reimbursement, [ev("submission_window", q)], [], DATES))[
        "submission_window"
    ]
    assert it.found and it.rule is None and it.due_date is None


def test_preauth_polarity_conflict() -> None:
    a, b = (
        "Pre-authorisation is required for planned treatment.",
        "Pre-authorisation is not required for day care.",
    )
    it = by_code(
        build_plan(
            ClaimType.cashless, [ev("preauth_required", a), ev("preauth_required", b)], [], DATES
        )
    )["preauth_required"]
    assert it.conflict and it.citation and a in it.citation.quote and b in it.citation.quote


def test_documents_one_item_each_and_missing_placeholder() -> None:
    e = [ev("documents_required", "the final hospital bill", "hospital_bills"),
         ev("documents_required", "the claim form", "claim_form"),
         ev("documents_required", "the claim form", "claim_form")]  # fmt: skip
    codes = [
        i.item_code
        for i in build_plan(ClaimType.reimbursement, e, [], DATES)
        if i.category is ItemCategory.document
    ]
    assert codes == ["doc_claim_form", "doc_hospital_bills"]
    assert "documents_required" in by_code(build_plan(ClaimType.reimbursement, [], [], DATES))


def test_general_only_under_general_and_policy_hides_it() -> None:
    g = [GeneralHit(item_code="doc_discharge_summary", passage_id="k1", version="v1", quote="A discharge summary is usually asked for."),
         GeneralHit(item_code="doc_claim_form", passage_id="k2", version="v1", quote="Claim forms are common."),
         GeneralHit(item_code="submission_window", passage_id="k3", version="v1", quote="Often 30 days."),  # not allowed
         GeneralHit(item_code="doc_claim_form", passage_id="k4", version="v1", quote="dup")]  # fmt: skip
    e = [ev("documents_required", "the discharge summary", "discharge_summary")]
    items = build_plan(ClaimType.reimbursement, e, g, DATES)
    gen = [i for i in items if i.category is ItemCategory.general]
    assert [i.item_code for i in gen] == ["general_doc_claim_form"]
    assert (
        gen[0].basis is Basis.general_information
        and gen[0].due_date is None
        and gen[0].rule is None
    )
    assert gen[0].citation and gen[0].citation.source_type is SourceType.public_info
    assert items[-1] is gen[0]
    assert "submission_window" in {
        i.item_code for i in items if i.category is ItemCategory.deadline
    }
    assert not any(
        i.category is not ItemCategory.general and i.basis is Basis.general_information
        for i in items
    )


def test_general_item_with_empty_version_dropped() -> None:
    g = [GeneralHit(item_code="doc_claim_form", passage_id="k", version="", quote="x")]
    assert not [
        i
        for i in build_plan(ClaimType.cashless, [], g, DATES)
        if i.category is ItemCategory.general
    ]


def test_item_cap() -> None:
    e = [ev("documents_required", f"proof number {i}", "other_named_document") for i in range(60)]
    items = build_plan(ClaimType.cashless, e, [], DATES)
    assert len(items) <= 40
    others = [i for i in items if i.label_code == "doc_other_named_document"]
    assert [i.item_code for i in others][:2] == [
        "doc_other_named_document",
        "doc_other_named_document_2",
    ]
    assert len(others) == 5 and len({i.item_code for i in items}) == len(items)


def test_model_data_outside_code_and_quote_is_ignored() -> None:
    # evidence for a topic of another claim type is ignored
    items = build_plan(
        ClaimType.reimbursement,
        [ev("preauth_required", "Pre-authorisation is required.")],
        [],
        DATES,
    )
    assert "preauth_required" not in by_code(items)


def test_found_false_items_have_nothing_attached() -> None:
    for it in build_plan(ClaimType.cashless, [ev("intimation_planned", PRE)], [], DATES):
        if not it.found:
            assert (it.basis, it.citation, it.rule, it.due_date, it.conflict) == (
                None,
                None,
                None,
                None,
                False,
            )


def test_due_dates_for_recompute() -> None:
    rule = {"amount": 30, "unit": "days", "relation": "after", "anchor": "discharge"}
    out = due_dates_for({"a": rule, "b": None, "c": {"bad": 1}}, DATES)
    assert out == {"a": date(2027, 1, 31), "b": None, "c": None}
    assert due_dates_for({"a": rule}, ClaimDates()) == {"a": None}


# ---- wording ----

BANNED = re.compile(
    r"approv|accept|payable|eligible|\bpaid\b|\bpay\b|entitled|guarantee|settle|\bcovered\b|will be",
    re.IGNORECASE,
)


@pytest.mark.parametrize("text", w.ALL_TEMPLATES)
def test_templates_clean(text: str) -> None:
    assert not re.search(r"\d", text)
    assert not re.search(r"http|www\.|@|\.com|\.in\b", text, re.IGNORECASE)
    assert not BANNED.search(text), text


def test_every_label_and_detail_in_a_full_plan_is_clean_and_quote_flagged() -> None:
    e = [ev("submission_window", SUB), ev("grievance_insurer", GRIEF, pid="p3", page=3),
         ev("documents_required", "the claim form", "claim_form"),
         ev("documents_required", "a certificate from the employer", "other_named_document")]  # fmt: skip
    g = [
        GeneralHit(
            item_code="doc_id_proof",
            passage_id="k",
            version="v",
            quote="Identity proof is often asked for.",
        )
    ]
    for it in build_plan(ClaimType.reimbursement, e, g, DATES):
        r = render(it)
        assert r.verbatim_fields == ("quote",)
        for s in r.template_strings():
            assert not BANNED.search(s), s
        if it.found:
            assert r.quote == (it.citation.quote if it.citation else None)
        else:
            assert r.quote is None
    sub = render(by_code(build_plan(ClaimType.reimbursement, e, [], DATES))["submission_window"])
    assert sub.due_note and "31 January 2027" in sub.due_note and "discharge" in sub.due_note
    other = render(
        by_code(build_plan(ClaimType.reimbursement, e, [], DATES))["doc_other_named_document"]
    )
    assert "employer" not in other.label and other.quote == "a certificate from the employer"


def test_render_not_found_has_no_contact_or_number() -> None:
    r = render(by_code(build_plan(ClaimType.cashless, [], [], DATES))["grievance_insurer"])
    assert not re.search(r"\d|http", r.detail) and "could not find" in r.detail


def test_render_deadline_notes() -> None:
    items = by_code(
        build_plan(
            ClaimType.cashless,
            [
                ev("intimation_planned", PRE),
                ev(
                    "intimation_emergency", "Inform the insurer about the emergency admission soon."
                ),
            ],
            [],
            DATES,
        )
    )
    assert "hours" in (render(items["intimation_planned"]).due_note or "")
    assert "could not turn" in (render(items["intimation_emergency"]).due_note or "")
    no_date = by_code(
        build_plan(ClaimType.reimbursement, [ev("submission_window", SUB)], [], ClaimDates())
    )
    assert "Add your discharge date" in (render(no_date["submission_window"]).due_note or "")


# Phrasings from T6's claim_fakes (conflicting_deadlines, injection) that the first stem list dropped.
@pytest.mark.parametrize(
    ("quote", "amount"),
    [
        ("Claim papers must reach the insurer within 15 days after discharge.", 15),
        ("Claim papers must reach the insurer within 21 days after discharge.", 21),
        ("Claim papers must reach the insurer within 30 days after the date of discharge.", 30),
        ("The claim must be received by us within 30 days of discharge.", 30),
        ("Send the claim to the insurer within 30 days of discharge.", 30),
    ],
)
def test_submission_phrasings_pass_stem_filter_and_parse(quote: str, amount: int) -> None:
    ps = [P("a", f"Intro. {quote} More text.")]
    got = verify_candidates(
        [Candidate(topic_code="submission_window", passage_id="a", quote=quote)], ps
    )
    assert len(got) == 1
    items = by_code(build_plan(ClaimType.reimbursement, got, [], DATES))
    assert items["submission_window"].rule is not None
    assert items["submission_window"].rule["amount"] == amount  # type: ignore[index]


# ---- a deadline clause offered for the wrong topic is dropped, so the item is not found ----

PLANNED = "Planned treatment must be intimated to the insurer at least 48 hours before admission."
EMERGENCY = "For emergency treatment, intimation must be given to the insurer within 24 hours after admission."


def _verified(topic: str, quote: str) -> list[VerifiedEvidence]:
    c = Candidate(topic_code=topic, passage_id="a", quote=quote)
    return verify_candidates([c], [P("a", quote)])


@pytest.mark.parametrize(
    ("topic", "quote"),
    [
        ("intimation_planned", EMERGENCY),
        (
            "intimation_planned",
            "In an emergency, the insurer must be informed within 24 hours after admission to hospital.",
        ),
        ("intimation_planned", "In an emergency, inform the insurer as soon as possible."),
        ("intimation_planned", "The insurer must be informed within 24 hours after admission."),
        ("intimation_emergency", PLANNED),
        ("intimation_emergency", "For planned treatment, inform the insurer as early as possible."),
        ("submission_window", "Claim documents must be submitted within 30 days of admission."),
    ],
)
def test_sibling_or_contradicting_clause_rejected(topic: str, quote: str) -> None:
    assert _verified(topic, quote) == []
    item = by_code(
        build_plan(
            ClaimType.cashless if "intimation" in topic else ClaimType.reimbursement,
            _verified(topic, quote),
            [],
            DATES,
        )
    )[topic]
    assert not item.found


@pytest.mark.parametrize(
    ("topic", "quote"),
    [
        ("intimation_planned", PLANNED),
        ("intimation_emergency", EMERGENCY),
        (
            "intimation_planned",
            "For non-emergency admission, inform the insurer 48 hours before admission.",
        ),
        (
            "submission_window",
            "Claim documents must be submitted within 10 working days after discharge from hospital.",
        ),
        (
            "submission_window",
            "Claim documents must be submitted within 30 days of the end of the treatment period.",
        ),
    ],
)
def test_own_topic_clause_kept(topic: str, quote: str) -> None:
    assert len(_verified(topic, quote)) == 1


def test_one_clause_stating_both_windows_serves_both_topics() -> None:
    both = (
        "Intimate planned admission 48 hours before admission and emergency admission "
        "within 24 hours after admission."
    )
    evidence = _verified("intimation_planned", both) + _verified("intimation_emergency", both)
    items = by_code(build_plan(ClaimType.cashless, evidence, [], DATES))
    for code in ("intimation_planned", "intimation_emergency"):
        assert items[code].found and items[code].rule is None and items[code].due_date is None


@pytest.mark.parametrize(
    "fragment",
    [
        "2. Intimation",
        "intimation must be given to the insurer",
        "intimation must be given to the insurer within 24 hours",
    ],
)
def test_heading_or_fragment_of_emergency_clause_is_not_planned(fragment: str) -> None:
    passage = P("a", f"2. Intimation\n(a) {EMERGENCY}")
    c = Candidate(topic_code="intimation_planned", passage_id="a", quote=fragment)
    assert verify_candidates([c], [passage]) == []


def test_neighbouring_emergency_sentence_does_not_reject_planned_clause() -> None:
    clause = "Notify the insurer 48 hours before admission."
    passage = P("a", f"In an emergency, inform us within 24 hours after admission. {clause}")
    c = Candidate(topic_code="intimation_planned", passage_id="a", quote=clause)
    assert len(verify_candidates([c], [passage])) == 1
