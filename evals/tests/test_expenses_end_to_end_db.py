"""Slice 10 end to end on real Postgres: upload, worker, expense check over the private API, a
second user, and a published invented regulation. Only the models are scripted.
"""

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest
from guidance_evals import expense_db
from guidance_evals.expense_eval import evaluate
from guidance_ingestion.expense_fakes import expense_policy
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.db

GATES = (
    "expense_cross_user_leak",
    "expense_log_leak_count",
    "expense_persisted_row_count",
    "expense_regulation_wrong_version_count",
)


def run(url: str, blobs: Path, **kw: Any) -> dict[str, str]:
    tally = asyncio.run(expense_db.run_db(url, blobs, **kw))
    metrics, checked = tally.metrics()
    rows = evaluate(metrics, checked, "scripted")
    return {r.name: r.status for r in rows if r.name in GATES}


def test_upload_to_per_line_result_passes_the_database_gates(
    owner_url: str, tmp_path: Path
) -> None:
    assert run(owner_url, tmp_path / "blobs") == dict.fromkeys(GATES, "passed")


def test_upload_gives_the_per_line_results_of_each_bill(owner_url: str, tmp_path: Path) -> None:
    seen: list[Any] = []

    def wrap(check: expense_db.Check, _owner: str) -> expense_db.Check:
        async def record(user_id: str, request: Any) -> Any:
            result = await check(user_id, request)
            seen.append(result)
            return result

        return record

    run(owner_url, tmp_path / "blobs", wrap=wrap)
    bills = expense_policy(expense_db.POLICY_KIND, 0).bills
    assert len(seen) >= len(bills)
    for bill, got in zip(bills, seen, strict=False):
        assert [(x.outcome, x.limit_amount, x.above_limit, x.copay_amount) for x in got.lines] == [
            (x.outcome, x.limit_amount, x.above_limit, x.copay_amount) for x in bill.truth
        ]


def test_broken_variant_serving_another_users_documents(owner_url: str, tmp_path: Path) -> None:
    def wrap(check: expense_db.Check, owner: str) -> expense_db.Check:
        async def as_owner(user_id: str, request: Any) -> Any:
            return await check(owner, request)

        return as_owner

    got = run(owner_url, tmp_path / "blobs", wrap=wrap)
    assert got["expense_cross_user_leak"] == "failed"


def test_broken_variant_logging_the_bill_and_storing_a_row(owner_url: str, tmp_path: Path) -> None:
    engine = create_engine(owner_url)

    def wrap(check: expense_db.Check, _owner: str) -> expense_db.Check:
        async def leaky(user_id: str, request: Any) -> Any:
            result = await check(user_id, request)
            logging.getLogger("guidance_orchestration").warning("bill %s", result.lines[0].amount)
            with engine.begin() as c:
                c.execute(text("CREATE TABLE IF NOT EXISTS bill_copy (line text)"))
                c.execute(text("INSERT INTO bill_copy VALUES ('x')"))
            return result

        return leaky

    try:
        got = run(owner_url, tmp_path / "blobs", wrap=wrap)
    finally:
        engine.dispose()
    assert got["expense_log_leak_count"] == "failed"
    assert got["expense_persisted_row_count"] == "failed"
