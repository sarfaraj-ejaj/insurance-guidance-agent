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


# --- Slice 4 settings and errors -----------------------------------------------------------

from guidance_core import AuthenticationError, Settings, SettingsError, TooManyRequestsError  # noqa: E402

_GOOD = "x" * 32
_AUTH_VARS = (
    "AUTH_DATABASE_URL", "AUTH_PEPPER", "PHONE_KEY", "OTP_SENDER", "ALLOW_STUB_IDENTITY",
    "SESSION_IDLE_HOURS", "TRUSTED_PROXY_HOPS", "ENV",
)  # fmt: skip


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for v in _AUTH_VARS:
        monkeypatch.delenv(f"GUIDANCE_{v}", raising=False)


def _s(**kw: object) -> Settings:
    return Settings(_env_file=None, **kw)  # type: ignore[call-arg, arg-type]


def _prod_ok(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "env": "prod",
        "auth_pepper": _GOOD,
        "phone_key": "y" * 32,
        "auth_database_url": "postgresql+psycopg://real:real@db/guidance",
        "otp_sender": "console",  # replaced below; no prod sender exists yet
    }
    base.update(over)
    return base


def test_auth_defaults() -> None:
    s = _s()
    assert s.otp_sender == "console"
    assert (s.session_idle_hours, s.session_absolute_days) == (24, 7)
    assert (s.otp_ttl_seconds, s.trusted_proxy_hops, s.otp_daily_sms_budget) == (300, 0, 2000)
    assert s.allow_stub_identity is False
    assert s.auth_pepper.get_secret_value() and s.phone_key.get_secret_value()


def test_auth_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GUIDANCE_ALLOW_STUB_IDENTITY", "1")
    monkeypatch.setenv("GUIDANCE_SESSION_IDLE_HOURS", "2")
    monkeypatch.setenv("GUIDANCE_TRUSTED_PROXY_HOPS", "1")
    monkeypatch.setenv("GUIDANCE_OTP_SENDER", "memory")
    s = _s()
    assert s.allow_stub_identity is True
    assert (s.session_idle_hours, s.trusted_proxy_hops, s.otp_sender) == (2, 1, "memory")


@pytest.mark.parametrize("env", ["local", "test"])
def test_local_and_test_allow_fake_defaults(env: str) -> None:
    assert _s(env=env, allow_stub_identity=True).env == env


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_strict_envs_refuse_defaults_and_unsafe_flags(env: str) -> None:
    with pytest.raises(SettingsError) as ei:
        _s(env=env)
    msg = str(ei.value)
    for field in ("auth_pepper", "phone_key", "auth_database_url", "otp_sender"):
        assert field in msg


@pytest.mark.parametrize("env", ["staging", "prod"])
@pytest.mark.parametrize("field", ["auth_pepper", "phone_key"])
@pytest.mark.parametrize("bad", ["", "short-secret", "z" * 31])
def test_strict_envs_refuse_missing_or_short_secrets(env: str, field: str, bad: str) -> None:
    with pytest.raises(SettingsError) as ei:
        _s(**_prod_ok(env=env, **{field: bad}))
    assert field in str(ei.value)
    if bad:
        assert bad not in str(ei.value)


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_strict_envs_refuse_stub_identity_and_missing_db(env: str) -> None:
    with pytest.raises(SettingsError, match="allow_stub_identity"):
        _s(**_prod_ok(env=env, allow_stub_identity=True))
    with pytest.raises(SettingsError, match="auth_database_url"):
        _s(**_prod_ok(env=env, auth_database_url=""))


def test_strict_env_fails_closed_without_production_sender() -> None:
    # console/memory are the only senders in this slice, so staging/prod cannot start yet.
    for sender in ("console", "memory"):
        with pytest.raises(SettingsError, match="otp_sender"):
            _s(**_prod_ok(otp_sender=sender))


def test_secrets_never_in_repr_or_error() -> None:
    s = _s(auth_pepper="super-secret-pepper-value", phone_key="super-secret-phone-key")
    text = repr(s) + str(s) + str(s.model_dump()) + s.model_dump_json()
    assert "super-secret" not in text
    with pytest.raises(SettingsError) as ei:
        _s(**_prod_ok(auth_pepper="short-secret-value"))
    assert "short-secret-value" not in str(ei.value) + repr(ei.value)


def test_auth_errors() -> None:
    a = AuthenticationError()
    assert (a.status, a.code) == (401, "unauthenticated")
    assert isinstance(a, GuidanceError)
    t = TooManyRequestsError(retry_after_seconds=42)
    assert (t.status, t.code, t.retry_after_seconds) == (429, "too_many_requests", 42)
    assert TooManyRequestsError().retry_after_seconds == 60
    assert NotFoundError("x").status == 404
