"""Smoke check: can this environment reach the local Ollama and which models does it list?"""

import json
import os
import urllib.request

base = os.environ.get("GUIDANCE_OLLAMA_BASE_URL", "http://localhost:11434")
with urllib.request.urlopen(f"{base}/api/tags", timeout=5) as resp:  # noqa: S310 - local URL from settings
    names = sorted(m["name"] for m in json.load(resp)["models"])
print(f"Ollama at {base}: {', '.join(names)}")
