"""``POST /v1/private/expense-check`` (Slice 10). Private app only.

Thin: validate, call the one flow function, return what it returns. Nothing is stored. Bill data,
document ids and user ids are never logged: counts, durations, error codes and class names only.
"""

import asyncio
import time
from typing import Annotated

from fastapi import APIRouter, Depends
from guidance_core import GuidanceError, NotFoundError, get_logger
from guidance_domain import ExpenseAssessment, ExpenseRequest
from pydantic import Field, StringConstraints

from guidance_api.common import BusyError
from guidance_api.deps import UserId
from guidance_api.expense_wiring import ExpenseRuntime, build_runtime

log = get_logger("guidance_api")

BUDGET_S = 45.0
UNAVAILABLE = "The bill could not be checked right now. Please try again."
CONFLICTS = {
    "policy_required": "Choose a policy document.",
    "policy_not_ready": "A chosen document is not ready yet.",
}
DocId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class ExpenseCheckRequest(ExpenseRequest):
    """The domain request with the API's limits on document ids."""

    policy_document_id: DocId
    supporting_document_ids: list[DocId] = Field(default_factory=list, max_length=3)


class ExpenseUnavailableError(GuidanceError):
    code = "assessment_failed"
    status = 503


class ExpenseConflictError(GuidanceError):
    status = 409


_runtime_cache: list[ExpenseRuntime] = []


def get_expense_runtime() -> ExpenseRuntime:
    """Built on first request, never at import time. Tests override this dependency."""
    if not _runtime_cache:
        try:
            _runtime_cache.append(build_runtime())
        except Exception as exc:
            log.error("expense_wiring_failure type=%s", type(exc).__name__)
            raise ExpenseUnavailableError(UNAVAILABLE) from None
    return _runtime_cache[0]


def _api_error(exc: Exception) -> GuidanceError:
    """The fixed API error for a failed check. Reads ``code`` only, never a message."""
    code = getattr(exc, "code", None)
    if isinstance(exc, NotFoundError) or code == "not_found":
        return NotFoundError("Document not found.")  # missing and foreign look the same
    if isinstance(code, str) and code in CONFLICTS:
        return ExpenseConflictError(CONFLICTS[code], code=code)
    if code == "gateway_busy":
        return BusyError()
    return ExpenseUnavailableError(UNAVAILABLE)


router = APIRouter()


@router.post(
    "/v1/private/expense-check",
    response_model=ExpenseAssessment,
    responses={
        404: {"description": "A chosen document was not found."},
        409: {"description": "policy_required or policy_not_ready."},
        503: {"description": "gateway_busy or assessment_failed. Never a partial result."},
    },
)
async def check_expense(
    body: ExpenseCheckRequest,
    user_id: UserId,
    rt: Annotated[ExpenseRuntime, Depends(get_expense_runtime)],
) -> ExpenseAssessment:
    start = time.perf_counter()
    try:
        async with asyncio.timeout(BUDGET_S):
            result = await rt.check(user_id, body)
    except Exception as exc:
        error = _api_error(exc)
        log.error("expense_check_failed code=%s type=%s", error.code, type(exc).__name__)
        raise error from None
    log.info(
        "expense_checked lines=%d docs=%d latency_ms=%d",
        len(result.lines),
        1 + len(body.supporting_document_ids),
        int((time.perf_counter() - start) * 1000),
    )
    return result
