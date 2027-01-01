"""Versioned prompt files: ``prompts/public_chat/<name>.<version>.md`` plus ``.schema.json``."""

import json
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

PROMPT_DIR_ENV = "GUIDANCE_PROMPTS_DIR"
PROMPT_SET = "public_chat"
CURRENT_VERSIONS: dict[str, str] = {
    "classify": "v4",
    "rewrite": "v1",
    "compose": "v1",
    "classify_rewrite": "v1",  # Slice 7: intent and search query in one call (private flow)
}


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str
    text: str
    schema: dict[str, Any]

    @property
    def version_id(self) -> str:
        return f"{self.name}.{self.version}"


def find_prompt_dir() -> Path:
    env = os.environ.get(PROMPT_DIR_ENV)
    if env:
        return Path(env)
    for base in (Path.cwd(), Path(__file__).resolve()):
        for parent in (base, *base.parents):
            candidate = parent / "prompts" / PROMPT_SET
            if candidate.is_dir():
                return candidate
    raise FileNotFoundError(f"prompts/{PROMPT_SET} not found; set {PROMPT_DIR_ENV}")


@lru_cache
def load_prompt(name: str, version: str | None = None) -> Prompt:
    version = version or CURRENT_VERSIONS[name]
    base = find_prompt_dir()
    text = (base / f"{name}.{version}.md").read_text(encoding="utf-8").strip()
    schema = json.loads((base / f"{name}.{version}.schema.json").read_text(encoding="utf-8"))
    return Prompt(name=name, version=version, text=text, schema=schema)
