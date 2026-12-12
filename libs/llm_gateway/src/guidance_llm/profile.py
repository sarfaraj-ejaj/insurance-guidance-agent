import os
from pathlib import Path

import yaml
from pydantic import BaseModel

from guidance_llm.errors import GatewayError
from guidance_llm.types import Task


class TaskConfig(BaseModel):
    model: str
    timeout_s: float = 120.0
    think: bool = False


class EmbedConfig(BaseModel):
    model: str
    timeout_s: float = 60.0


class Profile(BaseModel):
    name: str
    tasks: dict[Task, TaskConfig]
    embed: EmbedConfig


def find_config(start: Path | None = None) -> Path:
    """GUIDANCE_MODELS_CONFIG, else the nearest ``config/models.yaml`` above cwd or this file."""
    env = os.environ.get("GUIDANCE_MODELS_CONFIG")
    if env:
        return Path(env)
    for base in (start or Path.cwd(), Path(__file__).resolve()):
        for parent in (base, *base.parents):
            candidate = parent / "config" / "models.yaml"
            if candidate.is_file():
                return candidate
    raise GatewayError("config/models.yaml not found", code="gateway_config")


def load_profile(name: str, path: Path | None = None) -> Profile:
    cfg_path = path or find_config()
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    raw = (data.get("profiles") or {}).get(name)
    if raw is None:
        raise GatewayError(f"unknown model profile: {name}", code="gateway_config")
    profile = Profile(name=name, tasks=raw["tasks"], embed=raw["embed"])
    missing = [t.value for t in Task if t not in profile.tasks]
    if missing:
        raise GatewayError(f"profile {name} lacks tasks: {missing}", code="gateway_config")
    return profile
