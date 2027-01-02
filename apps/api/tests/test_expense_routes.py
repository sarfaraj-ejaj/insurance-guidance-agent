"""``POST /v1/private/expense-check`` with a fake flow (no database, no model)."""

import asyncio
import logging
import subprocess
import sys
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

import httpx
import pytest
from auth_helpers import stub_app
from guidance_api import expenses
from guidance_api.expense_wiring import ExpenseRuntime
from guidance_api.expenses import get_expense_runtime
from guidance_api.public_app import create_public_app
from guidance_core import NotFoundError
from guidance_domain import (
    ExpenseAssessment,
    ExpenseRequest,
    LineResult,
    Outcome,
)

URL = "/v1/private/expense-check"
H_A = {"X-Test-User-Id": "user-a"}
H_B = {"X-Test-User-Id": "user-b"}
SECRET = "hunter2 room rent quote"


def body(**over: Any) -> dict[str, Any]:
    return {
        "policy_document_id": "doc_policy",
        "admission_date": "2026-11-02",
        "lines": [{"category": "room_rent", "amount": "24000.00", "days": 3}],
    } | over


def assessment(request: ExpenseRequest) -> ExpenseAssessment:
    return ExpenseAssessment(
        lines=[
            LineResult(
                index=n,
                category=line.category,
                amount=line.amount,
                days=line.days,
                outcome=Outcome.cannot_determine,
            )
            for n, line in enumerate(request.lines)
        ],
        disclaimer="This is guidance, not a claim decision.",
    )


class Coded(Exception):
    """Stands for ``ExpenseUnavailable(code)`` and gateway errors: the route reads ``code``."""

    def __init__(self, code: str) -> None:
        super().__init__(SECRET)
        self.code = code


Check = Callable[[str, ExpenseRequest], Awaitable[ExpenseAssessment]]


class Flow:
    """Only ``user-a`` owns ``doc_policy``."""

    def __init__(self, error: BaseException | None = None, delay: float = 0.0) -> None:
        self.calls: list[tuple[str, ExpenseRequest]] = []
        self.error, self.delay = error, delay

    async def __call__(self, user_id: str, request: ExpenseRequest) -> ExpenseAssessment:
        self.calls.append((user_id, request))
        await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        if user_id != "user-a" or request.policy_document_id != "doc_policy":
            raise Coded("not_found")
        return assessment(request)


async def post(
    flow: Check, payload: Any = None, headers: dict[str, str] | None = H_A
) -> httpx.Response:
    app = stub_app()
    app.dependency_overrides[get_expense_runtime] = lambda: ExpenseRuntime(flow)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as client:
        return await client.post(URL, json=body() if payload is None else payload, headers=headers)


async def test_returns_the_assessment_with_decimal_strings() -> None:
    flow = Flow()
    r = await post(flow)
    assert r.status_code == 200, r.text
    line = r.json()["lines"][0]
    assert line["amount"] == "24000.00" and line["limit_amount"] is None
    assert r.json()["disclaimer"]
    user_id, request = flow.calls[0]
    assert user_id == "user-a" and request.lines[0].amount == Decimal("24000.00")
    assert str(request.admission_date) == "2026-11-02"


async def test_identity_is_required_and_the_flow_not_called() -> None:
    flow = Flow()
    assert (await post(flow, headers=None)).status_code == 401
    assert not flow.calls


LINE = {"category": "medicines", "amount": "10.00"}


@pytest.mark.parametrize(
    "payload",
    [
        body(lines=[]),
        body(lines=[LINE] * 31),
        body(lines=[{"category": "room_rent", "amount": "10"}]),  # days missing
        body(lines=[LINE | {"days": 2}]),  # days not accepted
        body(lines=[LINE | {"amount": "0"}]),
        body(lines=[LINE | {"amount": "1.001"}]),
        body(lines=[LINE | {"amount": "100000000.01"}]),
        body(lines=[LINE | {"category": "spa"}]),
        body(lines=[LINE | {"note": SECRET}]),
        body(supporting_document_ids=["a", "b", "c", "d"]),
        body(policy_document_id="../x"),
        body(supporting_document_ids=["a b"]),
        body(sum_insured="500000"),
        {"lines": [LINE]},
    ],
)
async def test_invalid_requests_are_422_and_echo_no_values(payload: dict[str, Any]) -> None:
    flow = Flow()
    r = await post(flow, payload)
    assert r.status_code == 422, r.text
    assert SECRET not in r.text
    assert not flow.calls


async def test_another_users_document_is_the_same_404_as_a_missing_one() -> None:
    foreign = await post(Flow(), headers=H_B)
    missing = await post(Flow(), body(policy_document_id="doc_none"))
    raised = await post(Flow(NotFoundError(SECRET)))
    for r in (foreign, missing, raised):
        assert r.status_code == 404 and SECRET not in r.text
    strip = lambda r: {k: v for k, v in r.json().items() if k != "request_id"}  # noqa: E731
    assert strip(foreign) == strip(missing) == strip(raised)


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (Coded("policy_required"), 409, "policy_required"),
        (Coded("policy_not_ready"), 409, "policy_not_ready"),
        (Coded("gateway_busy"), 503, "gateway_busy"),
        (Coded("assessment_failed"), 503, "assessment_failed"),
        (Coded("gateway_timeout"), 503, "assessment_failed"),
        (Coded("something_new"), 503, "assessment_failed"),
        (TimeoutError(SECRET), 503, "assessment_failed"),
        (RuntimeError(SECRET), 503, "assessment_failed"),
    ],
)
async def test_failures_are_fixed_errors_with_no_partial_result(
    error: Exception, status: int, code: str
) -> None:
    r = await post(Flow(error))
    assert r.status_code == status, r.text
    assert r.json()["type"] == f"urn:guidance:error:{code}"
    assert SECRET not in r.text and "lines" not in r.json()
    assert ("retry-after" in r.headers) == (code == "gateway_busy")


async def test_the_request_is_stopped_at_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    assert expenses.BUDGET_S == 45.0
    monkeypatch.setattr(expenses, "BUDGET_S", 0.01)
    r = await post(Flow(delay=5))
    assert r.status_code == 503
    assert r.json()["type"] == "urn:guidance:error:assessment_failed"


async def test_wiring_failure_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> ExpenseRuntime:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(expenses, "build_runtime", boom)
    monkeypatch.setattr(expenses, "_runtime_cache", [])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=stub_app()), base_url="http://t"
    ) as client:
        r = await client.post(URL, json=body(), headers=H_A)
    assert r.status_code == 503 and SECRET not in r.text


@pytest.mark.parametrize("error", [None, RuntimeError(SECRET), Coded("assessment_failed")])
async def test_no_bill_data_is_logged(
    error: Exception | None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await post(Flow(error))
    logged = "\n".join(r.getMessage() for r in caplog.records if r.name == "guidance_api")
    assert logged
    for value in ("24000", "room_rent", "2026-11-02", "hunter2", "doc_policy", "user-a"):
        assert value not in logged


async def test_the_public_app_has_no_such_route() -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_public_app()), base_url="http://t"
    ) as client:
        assert (await client.post(URL, json=body())).status_code == 404


def test_the_public_app_imports_no_expense_code() -> None:
    code = (
        "import sys, guidance_api.public_app as p; p.create_public_app();"
        "bad=[m for m in sys.modules if m.startswith('guidance_') and 'expense' in m"
        " and not m.startswith(('guidance_domain', 'guidance_reasoning', 'guidance_safety'))];"
        "assert not bad, bad"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603
