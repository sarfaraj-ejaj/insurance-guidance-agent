"""The one seam between the expense-check route and the orchestration flow (Slice 10).

``build_runtime`` is called on the first request, never at import time, and cached by
``expenses.get_expense_runtime``; tests inject their own ``ExpenseRuntime`` instead.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from guidance_domain import ExpenseAssessment, ExpenseRequest


@dataclass(frozen=True)
class ExpenseRuntime:
    check: Callable[[str, ExpenseRequest], Awaitable[ExpenseAssessment]]


def build_runtime() -> ExpenseRuntime:
    """Real wiring (app role engine, local gateway). Imports the flow only when called."""
    from guidance_db import PgDocumentStore, PgPrivatePassageStore
    from guidance_db.session import get_engine
    from guidance_llm import create_gateway
    from guidance_orchestration.cache import process_term_cache
    from guidance_orchestration.claim_adapters import build_regulation_retriever
    from guidance_orchestration.expense_check import ExpenseDeps, check_expenses

    engine = get_engine()  # app role, never the owner
    deps = ExpenseDeps(
        gateway=create_gateway(),
        documents=PgDocumentStore(engine),
        passages=PgPrivatePassageStore(engine),
        regulation=build_regulation_retriever(),
        cache=process_term_cache(),
    )

    async def check(user_id: str, request: ExpenseRequest) -> ExpenseAssessment:
        return await check_expenses(user_id=user_id, request=request, deps=deps)

    return ExpenseRuntime(check)
