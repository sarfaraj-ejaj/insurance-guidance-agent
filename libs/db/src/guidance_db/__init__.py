"""Database access. Only this package talks to the database.

The auth and private-document stores are exposed lazily (PEP 562) so that
importing `guidance_db` in the public app does not load them.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from guidance_db.knowledge_store import (
    KnowledgeFilters,
    KnowledgeHit,
    PgPassageStore,
    public_engine,
)
from guidance_db.session import make_engine, session_scope
from guidance_db.urls import (
    derive_auth_url,
    get_app_database_url,
    get_auth_database_url,
    get_public_database_url,
    get_worker_database_url,
)

if TYPE_CHECKING:
    from guidance_db.auth_store import (
        PgAuthStore,
        PurgeResult,
        RequestCounts,
        SessionRow,
        SessionTimes,
        UserRow,
        VerifyCounts,
        VerifyOutcome,
        auth_engine,
    )
    from guidance_db.claim_store import ClaimLimitExceeded, PgClaimStore
    from guidance_db.document_store import (
        JobAlreadyOpen,
        PgDocumentStore,
        PgJobQueue,
        PgPrivatePassageStore,
        VersionConflict,
        worker_engine,
    )

_LAZY: dict[str, str] = {
    **dict.fromkeys(
        (
            "PgAuthStore",
            "PurgeResult",
            "RequestCounts",
            "SessionRow",
            "SessionTimes",
            "UserRow",
            "VerifyCounts",
            "VerifyOutcome",
            "auth_engine",
        ),
        "guidance_db.auth_store",
    ),
    **dict.fromkeys(("ClaimLimitExceeded", "PgClaimStore"), "guidance_db.claim_store"),
    **dict.fromkeys(
        (
            "JobAlreadyOpen",
            "PgDocumentStore",
            "PgJobQueue",
            "PgPrivatePassageStore",
            "VersionConflict",
            "worker_engine",
        ),
        "guidance_db.document_store",
    ),
}


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


__all__ = [
    "ClaimLimitExceeded",
    "JobAlreadyOpen",
    "PgAuthStore",
    "PgClaimStore",
    "PurgeResult",
    "RequestCounts",
    "SessionRow",
    "SessionTimes",
    "UserRow",
    "VerifyCounts",
    "VerifyOutcome",
    "VersionConflict",
    "auth_engine",
    "derive_auth_url",
    "get_auth_database_url",
    "KnowledgeFilters",
    "KnowledgeHit",
    "PgDocumentStore",
    "PgJobQueue",
    "PgPassageStore",
    "PgPrivatePassageStore",
    "get_app_database_url",
    "get_public_database_url",
    "get_worker_database_url",
    "make_engine",
    "public_engine",
    "session_scope",
    "worker_engine",
]
