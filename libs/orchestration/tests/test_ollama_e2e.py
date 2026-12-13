"""Real models. Warm first (cold start ~100 s), one model at a time, 3 documents only."""

import time
from pathlib import Path

import pytest
from guidance_domain import Behaviour, Passage
from guidance_knowledge import chunk, load_sources
from guidance_llm import Message, Task, create_gateway
from guidance_orchestration import answer_public_question
from guidance_retrieval import InMemoryIndex, Retriever

pytestmark = pytest.mark.ollama

DOCS = {"waiting-period-concept", "deductible-explained", "cashless-claim-flow"}
QUESTION = "What does a waiting period mean in a health insurance policy?"
RUNS = 5


def _root() -> Path:
    for p in Path(__file__).resolve().parents:
        if (p / "knowledge" / "synthetic").is_dir():
            return p
    raise FileNotFoundError("knowledge/synthetic")


async def _warm(gw, task: Task, schema: dict) -> None:  # noqa: ANN001
    t = time.perf_counter()
    await gw.complete(
        task, [Message(role="user", content='Reply with JSON {"ok": true}')], json_schema=schema
    )
    print(f"warm {task.value}: {time.perf_counter() - t:.1f}s")


async def test_real_models_end_to_end() -> None:
    gw = create_gateway()
    docs = [d for d in load_sources(_root() / "knowledge" / "synthetic") if d.id in DOCS]
    assert len(docs) == 3
    parents: dict[str, tuple[Passage, str]] = {}
    for d in docs:
        for c in chunk(d):
            parents.setdefault(
                c.parent_id,
                (
                    Passage(
                        id=c.parent_id,
                        source_id=d.id,
                        title=d.title,
                        section=c.section,
                        text=c.parent_text,
                        version=d.version,
                        line_of_business=d.line_of_business,
                        source_type=d.source_type,
                    ),
                    f"{d.title}. {c.section}. {c.parent_text}",
                ),
            )
    items = list(parents.values())
    vectors = await gw.embed([t for _, t in items])
    index = InMemoryIndex()
    for (p, _), v in zip(items, vectors, strict=True):
        index.add(p, v)
    retriever = Retriever(index, gw)

    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    await _warm(gw, Task.CLASSIFY, schema)
    await _warm(gw, Task.COMPOSE, schema)

    valid = 0
    for i in range(RUNS):
        t = time.perf_counter()
        r = await answer_public_question(
            QUESTION, signed_in=False, gateway=gw, retriever=retriever, request_id=f"e2e_{i}"
        )
        ok = r.behaviour is Behaviour.answer
        valid += ok
        print(f"run {i}: {r.behaviour.value} in {time.perf_counter() - t:.1f}s")
        if r.answer:
            for cl in r.answer.claims:
                print("  -", cl.text)
    print(f"schema+verify valid: {valid}/{RUNS}; failure rate {(RUNS - valid) / RUNS:.0%}")
    assert valid >= 1
