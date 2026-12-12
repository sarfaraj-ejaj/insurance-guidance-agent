import pytest
from guidance_llm import Message, Task, create_gateway

pytestmark = pytest.mark.ollama

SCHEMA = {
    "type": "object",
    "properties": {"label": {"type": "string", "enum": ["claim", "other"]}},
    "required": ["label"],
}


async def test_real_classify_and_embed():
    gateway = create_gateway()
    try:
        c = await gateway.complete(
            Task.CLASSIFY,
            [Message(role="user", content="My car was hit by a truck; I want to file a claim.")],
            json_schema=SCHEMA,
        )
        print(f"classify latency_ms={c.latency_ms} tokens={c.prompt_tokens}/{c.completion_tokens}")
        assert c.parsed is not None and c.parsed["label"] in {"claim", "other"}
        assert "<think>" not in c.text

        vecs = await gateway.embed(["health insurance claim"])
        assert len(vecs) == 1 and len(vecs[0]) > 100
    finally:
        await gateway.aclose()
