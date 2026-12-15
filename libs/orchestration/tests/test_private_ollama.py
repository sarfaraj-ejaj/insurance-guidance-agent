"""Real models on a fake policy. Skipped by default; run once with ``-m ollama``."""

import pytest
from guidance_domain import Behaviour, Outcome
from guidance_llm import create_gateway
from guidance_orchestration.private_chat import PrivateDeps, answer_private_question
from guidance_orchestration.private_passages import row_to_passage

pytestmark = pytest.mark.ollama

TEXT = (
    "Section 4. Hospitalisation. We pay the reasonable cost of in-patient hospital treatment, "
    "including knee replacement surgery, up to the sum insured shown in the schedule. "
    "Section 7. Exclusions. Cosmetic surgery is not covered under this policy."
)


class OnePassage:
    async def search(self, user_id, query, *, document_ids=None, k=5):  # noqa: ANN001, ANN201
        p = row_to_passage(
            {"id": "p1", "document_id": "doc1", "page": 2, "heading": None, "text": TEXT}
        )
        return [p.model_copy(update={"score": 0.0328})]


class NoFields:
    async def get_fields(self, user_id, document_id):  # noqa: ANN001, ANN201
        return []


async def test_real_models_private_question() -> None:
    d = PrivateDeps(create_gateway(), OnePassage(), NoFields())
    r = await answer_private_question(
        user_id="smoke-user", question="Is knee replacement surgery covered by my policy?", deps=d
    )
    print(r.behaviour, r.answer.outcome if r.answer else None, r.finding_count, r.verified_count)
    assert r.behaviour in (Behaviour.answer, Behaviour.abstain)
    if r.answer:
        text = " ".join(c.text for c in r.answer.claims).lower()
        assert "you are covered" not in text and "will be paid" not in text
        assert r.answer.outcome is not Outcome.appears_not_covered
