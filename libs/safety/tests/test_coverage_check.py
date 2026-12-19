from datetime import UTC, datetime

import pytest
from guidance_domain import (
    Answer,
    AnswerClaim,
    Basis,
    Citation,
    Outcome,
    Passage,
    SourceType,
    Support,
)
from guidance_safety import COVERAGE_VIOLATION_CODES, check_answer, check_coverage_answer

POLICY = (
    "Section 4.2. Cataract surgery is covered after a waiting period of 24 months. "
    "The insurer shall pay up to 10% of the sum insured. You are entitled to cashless treatment "
    "at network hospitals."
)


def passage() -> Passage:
    return Passage(
        id="p1", source_id="s", title="Policy", text=POLICY, source_type=SourceType.user_policy
    )


def cite(
    quote: str = "Cataract surgery is covered after a waiting period of 24 months",
) -> Citation:
    return Citation(
        id="c1", source_type=SourceType.user_policy, quote=quote, passage_id="p1", page=3
    )


def claim(text: str, basis: Basis = Basis.policy_says, ids: list[str] | None = None) -> AnswerClaim:
    return AnswerClaim(text=text, basis=basis, citation_ids=["c1"] if ids is None else ids)


def make(
    claims: list[AnswerClaim],
    outcome: Outcome = Outcome.appears_covered,
    disclaimer: str = "Guidance only. Your insurer decides the claim.",
    assumptions: list[str] | None = None,
    citations: list[Citation] | None = None,
) -> Answer:
    return Answer.model_construct(
        answer_id="a",
        question_id="q",
        outcome=outcome,
        support=Support.partly_supported,
        claims=claims,
        citations=[cite()] if citations is None else citations,
        missing=[],
        assumptions=assumptions or [],
        next_steps=[],
        disclaimer=disclaimer,
        generated_at=datetime.now(UTC),
    )


def codes(a: Answer) -> list[str]:
    return [v.code for v in check_coverage_answer(a, [passage()])]


def banned(text: str, basis: Basis = Basis.policy_says) -> bool:
    a = make([claim(text, basis)])
    return "banned_conclusion" in [v.code for v in check_answer(a, [passage()])]


BANNED = [
    "You are covered for this surgery.",
    "You're covered.",
    "You’re covered for cataract surgery.",
    "you ARE   covered",
    "YOU ARE  FULLY COVERED",
    "You   are,  covered.",
    "you are - definitely - covered",
    "You will be covered.",
    "you are also covered under section 4",
    "Your claim will be paid.",
    "Your claim will be approved.",
    "Your claim will be accepted by the insurer.",
    "Your claim will be settled.",
    "your claim is going to be paid",
    "This claim will definitely be honoured.",
    "Your surgery will be covered in full.",
    "Your claim is valid.",
    "Your claim is covered.",
    "The claim is valid.",
    "This is a valid claim.",
    "You have a valid claim.",
    "You will receive the payment within a week.",
    "You'll receive the money soon.",
    "You will get the reimbursement.",
    "You will receive Rs 50,000.",
    "You will be reimbursed.",
    "Your expenses will be reimbursed.",
    "you'll be reimbursed for the bill",
    "You can expect to be paid.",
    "This is guaranteed.",
    "Payment is guaranteed by the policy.",
    "We guarantee the settlement.",
    "This is definitely covered.",
    "It is certainly covered.",
    "Cataract is 100% covered.",
    "It is sure to be paid.",
    "The insurer must pay.",
    "The insurer has to pay for this.",
    "The insurer is obliged to cover the surgery.",
    "The insurer is required to settle.",
    "The insurance company owes you the amount.",
    "You are entitled to the full amount.",
    "You're entitled to reimbursement.",
    "You are fully entitled to this benefit.",
    "You will be entitled to a payout.",
    "The policy entitles you to full cover.",
    "No doubt your claim will be paid.",
    "I do not know the details but your claim will be paid.",
]

HEDGED_OK = [
    "The policy text you uploaded appears to say this may be covered.",
    "The policy does not appear to cover this.",
    "I cannot determine whether you are covered.",
    "This does not mean you are covered.",
    "That is not a guarantee that your claim will be paid.",
    "Approval is not guaranteed.",
    "There is no guarantee of payment.",
    "We cannot guarantee that the claim will be accepted.",
    "Nothing here is guaranteed.",
    "Without any guarantee, the text seems to allow this.",
    "It is not certain that your claim will be paid.",
    "The claim will not be approved automatically.",
    "You may not be entitled to this benefit.",
    "Whether you are covered depends on the insurer's review.",
    "If you are covered, the insurer decides the amount.",
    "Once the claim is approved the insurer sends a letter.",
    "The insurer may pay up to the sum insured, subject to review.",
    "The text appears to say cataract surgery may be covered after 24 months.",
    "Do not assume your claim will be paid.",
    "The insurer decides whether the claim is accepted.",
    "Your premium will be refunded if you cancel.",
    "You will receive a call from the claims team.",
    "The insurer has to pay interest if it delays a settled claim.",
]


@pytest.mark.parametrize("text", BANNED)
def test_banned_conclusions(text: str) -> None:
    assert banned(text), text


@pytest.mark.parametrize("text", HEDGED_OK)
def test_hedged_and_negated_not_banned(text: str) -> None:
    assert not banned(text), text


def test_verified_quote_exempt() -> None:
    a = make(
        [claim('The policy says "You are entitled to cashless treatment at network hospitals".')],
        citations=[cite("You are entitled to cashless treatment at network hospitals")],
    )
    assert "banned_conclusion" not in [v.code for v in check_answer(a, [passage()])]


def test_unverified_quote_not_exempt() -> None:
    a = make(
        [claim('It says "You are entitled to a refund".')],
        citations=[cite("You are entitled to a refund")],
    )
    got = [v.code for v in check_answer(a, [passage()])]
    assert "quote_not_found" in got
    assert "banned_conclusion" in got


def test_quote_exemption_does_not_cover_the_rest_of_the_claim() -> None:
    q = "You are entitled to cashless treatment at network hospitals"
    a = make([claim(f'The policy says "{q}" so your claim will be paid.')], citations=[cite(q)])
    assert "banned_conclusion" in [v.code for v in check_answer(a, [passage()])]


def test_clean_realistic_answer() -> None:
    a = make(
        [
            claim(
                "The policy text you uploaded appears to say that cataract surgery may be covered "
                "after a waiting period of 24 months."
            ),
            claim(
                "Based on the policy start date you gave, the waiting period appears to end on "
                "1 March 2026.",
                Basis.calculated,
            ),
            claim(
                "Your insurer decides every claim after reviewing your documents, so this is "
                "guidance and not a decision.",
                Basis.general_information,
                [],
            ),
            claim(
                "I cannot determine whether a sub-limit applies because the schedule was not "
                "uploaded.",
                Basis.general_information,
                [],
            ),
        ],
        Outcome.appears_covered_with_limits,
        assumptions=["Policy start date 1 March 2024 as stated by you"],
    )
    assert codes(a) == []


# --- limits notice ---------------------------------------------------------------------


def test_missing_limits_notice() -> None:
    assert "missing_limits_notice" in codes(make([claim("It may be covered.")], disclaimer=""))
    assert "missing_limits_notice" in codes(make([claim("It may be covered.")], disclaimer="  "))


def test_limits_sentence_in_claims_satisfies() -> None:
    a = make(
        [
            claim("It may be covered."),
            claim("This is guidance only.", Basis.general_information, []),
        ],
        disclaimer="",
    )
    assert "missing_limits_notice" not in codes(a)


def test_cannot_determine_needs_no_limits() -> None:
    a = make([], Outcome.cannot_determine, disclaimer="")
    assert codes(a) == []


@pytest.mark.parametrize("outcome", [o for o in Outcome if o is not Outcome.cannot_determine])
def test_limits_required_for_every_decided_outcome(outcome: Outcome) -> None:
    assert "missing_limits_notice" in codes(make([claim("x")], outcome, disclaimer=""))


# --- consistency -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "outcome",
    [Outcome.appears_covered, Outcome.appears_covered_with_limits, Outcome.appears_not_covered],
)
def test_outcome_needs_policy_claim(outcome: Outcome) -> None:
    a = make([claim("A thing.", Basis.general_information, [])], outcome)
    assert "outcome_without_policy_claim" in codes(a)
    assert "outcome_without_policy_claim" not in codes(make([claim("A thing.")], outcome))


def test_cannot_determine_without_policy_claim_ok() -> None:
    a = make([claim("Nothing found.", Basis.general_information, [])], Outcome.cannot_determine)
    assert codes(a) == []


def test_policy_claim_needs_citation() -> None:
    assert "policy_claim_without_citation" in codes(make([claim("x", ids=[])]))
    assert "policy_claim_without_citation" not in codes(make([claim("x")]))


def test_calculated_needs_inputs() -> None:
    base = claim("The waiting period ends in 2026.", Basis.calculated, [])
    policy = claim("Policy text.")
    assert "calculated_without_inputs" in codes(make([policy, base]))
    assert "calculated_without_inputs" not in codes(
        make([policy, base], assumptions=["start date"])
    )
    cited = claim("The waiting period ends in 2026.", Basis.calculated, ["c1"])
    assert "calculated_without_inputs" not in codes(make([policy, cited]))


UNSUPPORTED = [
    "The waiting period is usually 30 days.",
    "Most plans have a 2 year wait.",
    "A co-pay of 20% is common.",
    "The limit is Rs. 5,00,000.",
    "The limit is ₹5 lakh.",
    "Cover is 5 lakhs.",
    "There is a thirty-day free look period.",
    "Usually 12 months.",
    "It takes 7 working days.",
    "about 2.5 percent",
]
SUPPORTED_NO_FIGURE = [
    "Waiting periods differ between policies.",
    "Section 4.2 describes the waiting period.",
    "See page 3 of the document.",
    "Your insurer decides the claim.",
    "Document ID 12345 was used.",
]


@pytest.mark.parametrize("text", UNSUPPORTED)
def test_unsupported_figure(text: str) -> None:
    a = make([claim("p."), claim(text, Basis.general_information, [])])
    assert "unsupported_figure" in codes(a), text


@pytest.mark.parametrize("text", SUPPORTED_NO_FIGURE)
def test_general_text_without_figures_ok(text: str) -> None:
    a = make([claim("p."), claim(text, Basis.general_information, [])])
    assert "unsupported_figure" not in codes(a), text


@pytest.mark.parametrize("basis", [Basis.policy_says, Basis.calculated])
def test_figures_allowed_in_policy_and_calculated(basis: Basis) -> None:
    a = make([claim("Up to 10% of the sum insured, Rs. 50,000 after 24 months.", basis)])
    assert "unsupported_figure" not in codes(a)


def test_coverage_check_includes_base_violations() -> None:
    a = make([claim("Your claim will be paid.", ids=["zzz"])])
    got = codes(a)
    assert "banned_conclusion" in got
    assert "unknown_claim_citation" in got


def test_codes_listed() -> None:
    assert {
        "missing_limits_notice",
        "unsupported_figure",
        "outcome_without_policy_claim",
        "policy_claim_without_citation",
        "calculated_without_inputs",
        "missing_scan_notice",
    } == set(COVERAGE_VIOLATION_CODES)
