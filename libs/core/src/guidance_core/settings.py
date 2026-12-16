from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Fake values for local/test only. They are refused in staging/prod.
LOCAL_FAKE_AUTH_PEPPER = "local-fake-pepper-do-not-use-outside-dev"
LOCAL_FAKE_PHONE_KEY = "local-fake-phone-key-do-not-use-outside-dev"
LOCAL_FAKE_AUTH_DATABASE_URL = (
    "postgresql+psycopg://guidance_auth:guidance_auth@localhost:5433/guidance"
)
MIN_SECRET_BYTES = 32
_STRICT_ENVS = ("staging", "prod")


class SettingsError(Exception):
    """Unsafe configuration.

    Deliberately not a ValueError, so pydantic does not wrap it and echo the inputs. Messages
    name fields only, never values.
    """


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GUIDANCE_", env_file=".env", extra="ignore")

    env: Literal["local", "test", "staging", "prod"] = "local"
    log_level: str = "INFO"
    database_url: str = "postgresql+psycopg://guidance:guidance@localhost:5433/guidance"
    ollama_base_url: str = "http://localhost:11434"
    model_profile: str = "local"
    # Where uploaded document blobs live in local development (git-ignored). Production storage
    # is a later decision (see docs/SLICE-2.md legal review items).
    blob_dir: str = ".data/blobs"

    # --- Slice 4 auth (docs/SLICE-4.md). Defaults are fake and only allowed in local/test.
    auth_database_url: str = LOCAL_FAKE_AUTH_DATABASE_URL
    auth_pepper: SecretStr = SecretStr(LOCAL_FAKE_AUTH_PEPPER)
    phone_key: SecretStr = SecretStr(LOCAL_FAKE_PHONE_KEY)
    otp_sender: Literal["console", "memory"] = "console"
    otp_ttl_seconds: int = 300
    otp_max_attempts: int = 5
    otp_request_cooldown_seconds: int = 60
    otp_requests_per_number_hour: int = 5
    otp_requests_per_ip_hour: int = 20
    otp_verify_per_ip_15min: int = 10
    otp_number_failures_per_hour: int = 10
    otp_number_lockout_minutes: int = 30
    otp_daily_sms_budget: int = 2000
    session_idle_hours: int = 24
    session_absolute_days: int = 7
    trusted_proxy_hops: int = 0
    # Version of the consent text the legal owner controls (placeholder until they set it).
    consent_version: str = "dev-unreviewed-0"
    allow_stub_identity: bool = False

    @model_validator(mode="after")
    def _refuse_unsafe_in_strict_envs(self) -> "Settings":
        if self.env not in _STRICT_ENVS:
            return self
        problems: list[str] = []
        secrets = {
            "auth_pepper": (self.auth_pepper.get_secret_value(), LOCAL_FAKE_AUTH_PEPPER),
            "phone_key": (self.phone_key.get_secret_value(), LOCAL_FAKE_PHONE_KEY),
        }
        for name, (value, fake) in secrets.items():
            if not value or value == fake:
                problems.append(f"{name} is missing or a local fake default")
            elif len(value.encode()) < MIN_SECRET_BYTES:
                problems.append(f"{name} is shorter than {MIN_SECRET_BYTES} bytes")
        if not self.auth_database_url or self.auth_database_url == LOCAL_FAKE_AUTH_DATABASE_URL:
            problems.append("auth_database_url is missing or a local fake default")
        if self.otp_sender in ("console", "memory"):
            problems.append("otp_sender must be a production sender")
        if self.allow_stub_identity:
            problems.append("allow_stub_identity must be false")
        if problems:
            raise SettingsError(f"unsafe settings for env={self.env}: " + "; ".join(problems))
        return self


@lru_cache
def get_settings() -> Settings:
    """Cached settings; call ``get_settings.cache_clear()`` in tests."""
    return Settings()
