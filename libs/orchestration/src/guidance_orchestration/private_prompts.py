"""Prompts for the private flow: ``prompts/private_chat/<name>.<version>.md`` (+ schema)."""

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

from guidance_reasoning import analysis_json_schema

from guidance_orchestration.prompts import PROMPT_DIR_ENV, Prompt

PRIVATE_PROMPT_SET = "private_chat"
PRIVATE_VERSIONS: dict[str, str] = {
    "analyse": "v2",
    "compose_private": "v1",
    "challenge": "v1",
    "relevance": "v1",
}


def find_private_prompt_dir() -> Path:
    env = os.environ.get(PROMPT_DIR_ENV)
    if env:
        return Path(env).parent / PRIVATE_PROMPT_SET
    for base in (Path.cwd(), Path(__file__).resolve()):
        for parent in (base, *base.parents):
            candidate = parent / "prompts" / PRIVATE_PROMPT_SET
            if candidate.is_dir():
                return candidate
    raise FileNotFoundError(f"prompts/{PRIVATE_PROMPT_SET} not found")


@lru_cache
def load_private_prompt(name: str, version: str | None = None) -> Prompt:
    version = version or PRIVATE_VERSIONS[name]
    base = find_private_prompt_dir()
    text = (base / f"{name}.{version}.md").read_text(encoding="utf-8").strip()
    schema: dict[str, Any]
    if name == "analyse":
        schema = analysis_json_schema()  # one source of truth: the reasoning package
    else:
        schema = json.loads((base / f"{name}.{version}.schema.json").read_text(encoding="utf-8"))
    return Prompt(name=name, version=version, text=text, schema=schema)
