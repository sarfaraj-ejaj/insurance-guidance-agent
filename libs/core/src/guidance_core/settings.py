from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GUIDANCE_", env_file=".env", extra="ignore")

    env: Literal["local", "test", "staging", "prod"] = "local"
    log_level: str = "INFO"
    database_url: str = "postgresql+psycopg://guidance:guidance@localhost:5433/guidance"
    ollama_base_url: str = "http://localhost:11434"
    model_profile: str = "local"


@lru_cache
def get_settings() -> Settings:
    """Cached settings; call ``get_settings.cache_clear()`` in tests."""
    return Settings()
