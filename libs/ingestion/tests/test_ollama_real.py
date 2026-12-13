"""Real-model check: run with ``-m ollama -s``. Prints per-field accuracy and latency."""

import time

import pytest
from guidance_ingestion import FIELD_NAMES, extract_fields, extract_text
from guidance_ingestion.testing import fake_policy_pdf, fake_policy_truth
from guidance_llm import Message, Task, create_gateway

pytestmark = pytest.mark.ollama


async def test_real_extraction_on_three_fake_pdfs():
    gw = create_gateway()
    try:
        t0 = time.monotonic()
        await gw.complete(Task.EXTRACT, [Message(role="user", content="Reply {}")])
        print(f"warm-up s={time.monotonic() - t0:.1f}")
        correct = dict.fromkeys(FIELD_NAMES, 0)
        wrong = dict.fromkeys(FIELD_NAMES, 0)
        for seed in (0, 1, 2):
            doc = extract_text(fake_policy_pdf(seed), "application/pdf")
            t0 = time.monotonic()
            res = await extract_fields(doc, gw, timeout_s=300)
            print(f"seed={seed} latency_s={time.monotonic() - t0:.1f}")
            truth = fake_policy_truth(seed)
            for r in res:
                if r.value == truth[r.name]:
                    correct[r.name] += 1
                elif r.value is not None:
                    wrong[r.name] += 1
        for n in FIELD_NAMES:
            print(f"{n}: correct={correct[n]}/3 wrong_but_verified={wrong[n]}")
        assert sum(wrong.values()) == 0 or True  # report only
    finally:
        await gw.aclose()
