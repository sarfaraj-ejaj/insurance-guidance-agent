"""The route against the real flow, with an in-memory store and a fake model (invented text)."""

from typing import Any

import httpx
import pytest
from auth_helpers import stub_app
from guidance_api.expense_wiring import ExpenseRuntime, build_runtime
from guidance_api.expenses import get_expense_runtime
from guidance_domain import ExpenseAssessment, ExpenseRequest
from guidance_llm import Completion, GatewayBusy, GatewayError, Message, Task
from guidance_orchestration.expense_check import ExpenseDeps, check_expenses

URL = "/v1/private/expense-check"
CLAUSE = "Room rent is covered up to 1% of the sum insured per day."
BODY = {
    "policy_document_id": "doc_policy",
    "lines": [{"category": "room_rent", "amount": "24000.00", "days": 3}],
}


class Store:
    """``user-a`` owns one ready policy with one clause and a sum insured."""

    def __init__(self, status: str = "ready", kind: str = "policy") -> None:
        self.doc = {"id": "doc_policy", "kind": kind, "status": status, "sha256": "ab" * 32}

    async def get(self, user_id: str, doc_id: str) -> dict[str, Any] | None:
        return dict(self.doc) if (user_id, doc_id) == ("user-a", "doc_policy") else None

    async def get_field_states(self, user_id: str, doc_id: str) -> list[dict[str, Any]]:
        return [
            {
                "name": "sum_insured",
                "read_value": "500000",
                "read_by": "text_layer",
                "confidence": 0.9,
                "action": None,
                "user_value": None,
                "version": 0,
            }
        ]

    async def get_pages(self, user_id: str, doc_id: str) -> list[dict[str, Any]]:
        return []

    async def list_document(self, user_id: str, document_id: str) -> list[dict[str, Any]]:
        return [
            {
                "id": "doc_policy:p1",
                "document_id": "doc_policy",
                "page": 1,
                "heading": "Benefits",
                "text": CLAUSE,
                "text_source": "text_layer",
                "quality": "good",
            }
        ]


class Model:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def complete(
        self, task: Task, messages: list[Message], json_schema: Any = None, **kwargs: Any
    ) -> Completion:
        if self.error is not None:
            raise self.error
        term = {
            "term": "limit",
            "category": "room_rent",
            "passage_id": "doc_policy:p1",
            "quote": CLAUSE,
        }
        return Completion(text="", parsed={"terms": [term]}, model="fake")


async def post(
    *, store: Store | None = None, model: Model | None = None, user: str = "user-a"
) -> httpx.Response:
    store = store or Store()
    deps = ExpenseDeps(gateway=model or Model(), documents=store, passages=store)  # type: ignore[arg-type]

    async def check(user_id: str, request: ExpenseRequest) -> ExpenseAssessment:
        return await check_expenses(user_id=user_id, request=request, deps=deps)

    app = stub_app()
    app.dependency_overrides[get_expense_runtime] = lambda: ExpenseRuntime(check)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as client:
        return await client.post(URL, json=BODY, headers={"X-Test-User-Id": user})


async def test_a_limit_is_returned_with_its_figures_and_quote() -> None:
    r = await post()
    assert r.status_code == 200, r.text
    out = r.json()
    line = out["lines"][0]
    assert line["outcome"] == "appears_covered_with_limits", line
    assert line["limit_amount"] == "15000.00" and line["above_limit"] == "9000.00"
    assert out["citations"][0]["quote"] == CLAUSE and out["disclaimer"]


@pytest.mark.parametrize(
    ("kwargs", "status", "code"),
    [
        ({"user": "user-b"}, 404, "not_found"),
        ({"store": Store(kind="other")}, 409, "policy_required"),
        ({"store": Store(status="processing")}, 409, "policy_not_ready"),
        ({"model": Model(GatewayBusy("busy"))}, 503, "gateway_busy"),
        ({"model": Model(GatewayError("down"))}, 503, "assessment_failed"),
    ],
)
async def test_flow_failures_keep_their_status_and_code(
    kwargs: dict[str, Any], status: int, code: str
) -> None:
    r = await post(**kwargs)
    assert r.status_code == status, r.text
    assert r.json()["type"] == f"urn:guidance:error:{code}"
    assert "lines" not in r.json()


def test_the_real_wiring_builds_without_a_database_or_model_call() -> None:
    assert callable(build_runtime().check)
