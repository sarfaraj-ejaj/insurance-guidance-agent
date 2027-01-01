"""`guidance_db` must not eagerly load the auth or private-document stores."""

import subprocess
import sys

LAZY = (
    "guidance_db.auth_store",
    "guidance_db.document_store",
    "guidance_db.claim_store",
    "guidance_db.library_store",
    "guidance_db.regulation_store",
)


def _run(code: str) -> None:
    result = subprocess.run(  # noqa: S603 - fixed interpreter, literal code
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_import_does_not_load_auth_or_document_store() -> None:
    _run(
        "import sys, guidance_db, guidance_db.knowledge_store\n"
        f"assert not [m for m in {LAZY!r} if m in sys.modules], sorted(sys.modules)\n"
    )


def test_from_import_loads_on_demand() -> None:
    _run(
        "import sys\n"
        "from guidance_db import PgAuthStore, auth_engine, VerifyOutcome, derive_auth_url\n"
        "assert 'guidance_db.auth_store' in sys.modules\n"
        "assert 'guidance_db.document_store' not in sys.modules\n"
        "from guidance_db import JobAlreadyOpen, PgDocumentStore, VersionConflict, worker_engine\n"
        "assert 'guidance_db.document_store' in sys.modules\n"
        "assert 'guidance_db.claim_store' not in sys.modules\n"
        "from guidance_db import PgClaimStore, ClaimLimitExceeded\n"
        "assert 'guidance_db.claim_store' in sys.modules\n"
    )


def test_unknown_name_raises_attribute_error() -> None:
    _run(
        "import guidance_db\n"
        "try:\n    guidance_db.nope\nexcept AttributeError:\n    pass\n"
        "else:\n    raise SystemExit(1)\n"
    )
