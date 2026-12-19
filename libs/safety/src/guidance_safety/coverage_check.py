"""Extra checks for answers about the user's own coverage (Slice 3).

``check_coverage_answer`` = ``check_answer`` plus: mandatory limits notice, outcome/evidence
consistency, policy-like figures that are not backed by a policy or calculated claim, and the
scan notice for answers that cite text read from a scan.
"""

import re
from collections.abc import Sequence

from guidance_domain import Answer, Basis, Outcome, Passage, TextSource

from guidance_safety.answer_check import MISSING_SCAN_NOTICE, Violation, check_answer, has_notice
from guidance_safety.banned import flatten, normalize

MISSING_LIMITS_NOTICE = "missing_limits_notice"
OUTCOME_WITHOUT_POLICY_CLAIM = "outcome_without_policy_claim"
POLICY_CLAIM_WITHOUT_CITATION = "policy_claim_without_citation"
CALCULATED_WITHOUT_INPUTS = "calculated_without_inputs"
UNSUPPORTED_FIGURE = "unsupported_figure"

COVERAGE_VIOLATION_CODES: tuple[str, ...] = (
    MISSING_LIMITS_NOTICE,
    OUTCOME_WITHOUT_POLICY_CLAIM,
    POLICY_CLAIM_WITHOUT_CITATION,
    CALCULATED_WITHOUT_INPUTS,
    UNSUPPORTED_FIGURE,
    MISSING_SCAN_NOTICE,
)

_LIMITS_SENTENCE = re.compile(
    r"guidance only|(?:is|are|this is|it is) (?:only )?guidance|not a (?:claim )?decision|"
    r"not (?:a )?(?:final )?(?:decision|approval|promise)|"
    r"(?:insurer|claims? (?:team|process)|company) (?:decides|makes the decision|will decide)"
)

_APPEARS_COVERED = {Outcome.appears_covered, Outcome.appears_covered_with_limits}

_NUM_WORDS = (
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|"
    r"thirty|forty|sixty|ninety|hundred|\d+)"
)
_FIGURE = re.compile(
    r"(?:₹|\brs\b\.?|\binr\b|\brupees?\b)\s*\d"
    r"|\d[\d,]*(?:\.\d+)?\s*(?:rupees?|rs\b|inr\b|lakhs?|lacs?|crores?)"
    r"|\d+(?:\.\d+)?\s*(?:%|percent|per\s?cent)"
    rf"|\b{_NUM_WORDS}[\s-]+(?:(?:calendar|working|business)\s+)?(?:days?|months?|years?|weeks?)\b"
)


def check_coverage_answer(
    answer: Answer,
    passages: list[Passage],
    *,
    scan_notice: str | None = None,
    notices: Sequence[str] = (),
) -> list[Violation]:
    """``scan_notice`` is the expected wording. It is required when a citation, or the passage it
    cites, was read by OCR, and must appear in the answer or in ``notices`` (shown beside it).
    """
    out = check_answer(answer, passages)

    shown = [answer.disclaimer, *answer.next_steps, *answer.assumptions, *notices]
    shown += [c.text for c in answer.claims]
    if _cites_scan(answer, passages) and not has_notice(scan_notice, shown):
        out.append(Violation(MISSING_SCAN_NOTICE, "scan-backed answer without the scan notice"))

    if answer.outcome is not Outcome.cannot_determine and not _has_limits_notice(answer):
        out.append(Violation(MISSING_LIMITS_NOTICE, "no disclaimer or guidance-only sentence"))

    policy_claims = [c for c in answer.claims if c.basis is Basis.policy_says]
    if (answer.outcome in _APPEARS_COVERED or answer.outcome is Outcome.appears_not_covered) and (
        not policy_claims
    ):
        out.append(
            Violation(
                OUTCOME_WITHOUT_POLICY_CLAIM, f"{answer.outcome.value} has no policy_says claim"
            )
        )

    for i, claim in enumerate(answer.claims):
        if claim.basis is Basis.policy_says and not claim.citation_ids:
            out.append(Violation(POLICY_CLAIM_WITHOUT_CITATION, f"claim {i} has no citation"))
        if claim.basis is Basis.calculated and not claim.citation_ids and not answer.assumptions:
            out.append(Violation(CALCULATED_WITHOUT_INPUTS, f"claim {i} states no inputs"))
        if claim.basis is Basis.general_information and _FIGURE.search(normalize(claim.text)):
            out.append(Violation(UNSUPPORTED_FIGURE, f"claim {i} has a figure without a source"))
    return out


def _cites_scan(answer: Answer, passages: list[Passage]) -> bool:
    # The passage is checked too: read_by defaults to text_layer if a caller forgets to set it.
    scanned = {p.id for p in passages if p.text_source is TextSource.ocr}
    return any(c.read_by is TextSource.ocr or c.passage_id in scanned for c in answer.citations)


def _has_limits_notice(answer: Answer) -> bool:
    if answer.disclaimer.strip():
        return True
    texts = [c.text for c in answer.claims] + answer.next_steps + answer.assumptions
    return any(_LIMITS_SENTENCE.search(flatten(normalize(t))) for t in texts)
