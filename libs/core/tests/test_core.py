import io
import json
import logging

import pytest
from guidance_core import (
    GuidanceError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
    configure_logging,
    get_logger,
    get_settings,
    new_id,
    request_id_var,
)


def test_settings_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    get_settings.cache_clear()
    for var in ("GUIDANCE_OLLAMA_BASE_URL", "GUIDANCE_MODEL_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GUIDANCE_ENV", "test")
    monkeypatch.setenv("GUIDANCE_LOG_LEVEL", "DEBUG")
    s = get_settings()
    assert s.env == "test"
    assert s.log_level == "DEBUG"
    assert s.model_profile == "local"
    assert s.ollama_base_url == "http://localhost:11434"
    assert get_settings() is s
    get_settings.cache_clear()


def test_error_statuses() -> None:
    assert NotFoundError("x").status == 404
    assert ValidationError("x").status == 422
    assert PermissionDeniedError("x").status == 403
    e = GuidanceError("boom")
    assert e.status == 500 and e.message == "boom" and e.code
    assert isinstance(NotFoundError("x"), Exception)


def test_new_id_sortable_unique() -> None:
    ids = [new_id("doc") for _ in range(2000)]
    assert all(i.startswith("doc_") for i in ids)
    assert len(set(ids)) == len(ids)
    assert ids == sorted(ids)


def _ours() -> list[logging.Handler]:
    return [h for h in logging.getLogger().handlers if getattr(h, "_guidance", False)]


def _capture() -> tuple[io.StringIO, logging.Handler]:
    configure_logging("INFO")

    buf = io.StringIO()
    handler = _ours()[0]
    assert isinstance(handler, logging.StreamHandler)
    handler.setStream(buf)
    return buf, handler


def test_json_logging_with_request_id() -> None:
    buf, _ = _capture()
    tok = request_id_var.set("req_1")
    try:
        get_logger("t").info("hello", extra={"doc_id": "doc_1"})
    finally:
        request_id_var.reset(tok)
    get_logger("t").info("no request")
    first, second = (json.loads(x) for x in buf.getvalue().splitlines())
    assert first["message"] == "hello"
    assert first["level"] == "INFO"
    assert first["request_id"] == "req_1"
    assert first["doc_id"] == "doc_1"
    assert "request_id" not in second


def test_configure_logging_idempotent() -> None:
    configure_logging("INFO")
    configure_logging("WARNING")
    assert len(_ours()) == 1
    assert logging.getLogger().level == logging.WARNING
