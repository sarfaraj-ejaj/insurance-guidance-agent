"""R1 + R9: the OpenAPI document is exported offline (never served) and the snapshot is current."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from guidance_api.openapi_export import Service, export_json, snapshot_path
from guidance_api.private_app import create_private_app  # noqa: F401  (import check)

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("service", ["private", "public"])
def test_committed_snapshot_is_current(service: Service) -> None:
    path = ROOT / "docs" / "api" / f"{service}.openapi.json"
    assert path.read_text(encoding="utf-8") == export_json(service), (
        f"{path.name} is stale: run `python -m guidance_api openapi --service {service} "
        f"--out docs/api/{service}.openapi.json`"
    )
    assert snapshot_path(service).name == path.name


@pytest.mark.parametrize("service", ["private", "public"])
def test_export_is_deterministic_and_has_no_secrets(service: Service) -> None:
    a, b = export_json(service), export_json(service)
    assert a == b and a.endswith("\n")
    doc = json.loads(a)
    assert doc["openapi"].startswith("3.")
    assert "gs_" not in a and "pepper" not in a.lower()


def test_cli_prints_the_same_document_to_stdout() -> None:
    out = subprocess.run(
        [sys.executable, "-m", "guidance_api", "openapi", "--service", "public"],
        capture_output=True, text=True, check=True, encoding="utf-8",
    )  # fmt: skip
    assert out.stdout == export_json("public")


def test_cli_rejects_an_unknown_service() -> None:
    r = subprocess.run(
        [sys.executable, "-m", "guidance_api", "openapi", "--service", "other"],
        capture_output=True, text=True,
    )  # fmt: skip
    assert r.returncode != 0


async def test_the_apps_still_do_not_serve_openapi_or_docs() -> None:
    import httpx
    from auth_helpers import stub_app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=stub_app()), base_url="http://t"
    ) as c:
        for path in ("/openapi.json", "/docs", "/redoc"):
            assert (await c.get(path)).status_code == 404


def test_public_has_only_chat_and_private_has_the_rest() -> None:
    pub = json.loads(export_json("public"))["paths"]
    priv = json.loads(export_json("private"))["paths"]
    assert "/v1/chat" in pub and not any(p.startswith("/v1/auth") for p in pub)
    for p in ("/v1/auth/consent", "/v1/documents/{doc_id}/pages/{page}", "/v1/private/chat"):
        assert p in priv


def test_conflict_codes_are_documented_with_examples() -> None:
    priv = json.loads(export_json("private"))["paths"]
    put = priv["/v1/documents/{doc_id}/fields/{name}"]["put"]["responses"]["409"]
    examples = put["content"]["application/problem+json"]["examples"]
    assert {"version_conflict", "document_not_ready"} <= set(examples)
    ex = examples["version_conflict"]["value"]
    assert ex["status"] == 409 and ex["type"] == "urn:guidance:error:version_conflict"
    assert "request_id" in ex
    re = priv["/v1/documents/{doc_id}/reprocess"]["post"]["responses"]["409"]
    assert "job_open" in re["content"]["application/problem+json"]["examples"]
    page = priv["/v1/documents/{doc_id}/pages/{page}"]["get"]["responses"]["409"]
    assert "document_not_ready" in page["content"]["application/problem+json"]["examples"]


def test_chat_response_has_structured_notices() -> None:
    for service in ("public", "private"):
        props = json.loads(export_json(service))["components"]["schemas"]["ChatResponse"][
            "properties"
        ]
        assert props["notices"]["type"] == "array" and props["scan_notice"]["type"] == "boolean"
