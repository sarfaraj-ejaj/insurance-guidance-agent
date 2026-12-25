"""Pure helpers of scripts/measure_speed.py (a throwaway measurement tool, no model calls)."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest


def _load() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "scripts" / "measure_speed.py"
    spec = importlib.util.spec_from_file_location("measure_speed", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ms = _load()


def test_est_tokens_rounds_up() -> None:
    assert ms.est_tokens(0) == 0
    assert ms.est_tokens(7) == 2
    assert ms.est_tokens(8) == 3


def test_tokens_per_second_handles_missing_values() -> None:
    assert ms.tokens_per_second(100, 2_000_000_000) == 50.0
    assert ms.tokens_per_second(None, 1) is None
    assert ms.tokens_per_second(10, 0) is None
    assert ms.tokens_per_second(True, 5) is None


def test_prompt_truncated_within_two_percent() -> None:
    assert ms.prompt_truncated(2048, 2048) is True
    assert ms.prompt_truncated(2010, 2048) is True
    assert ms.prompt_truncated(1900, 2048) is False
    assert ms.prompt_truncated(None, 2048) is None


def test_summarise() -> None:
    assert ms.summarise([]) is None
    assert ms.summarise([3, 1, 2]) == {"n": 3, "min": 1, "p50": 2, "max": 3}


def test_speedup() -> None:
    assert ms.speedup(30, 20) == 1.5
    assert ms.speedup(0, 20) is None


def test_numbers_only_keeps_no_text() -> None:
    data = {
        "message": {"content": "SECRET TEXT"},
        "load_duration": 2_500_000_000,
        "prompt_eval_count": 100,
        "prompt_eval_duration": 1_000_000_000,
        "eval_count": 50,
        "eval_duration": 2_000_000_000,
        "total_duration": 4_000_000_000,
        "model": "x",
    }
    rec = ms.numbers_only(data, 4100)
    assert "SECRET" not in str(rec)
    assert rec["load_ms"] == 2500
    assert rec["decode_tps"] == 25.0
    assert rec["prefill_tps"] == 100.0
    assert rec["wall_ms"] == 4100
    assert all(isinstance(v, (int, float, type(None))) for v in rec.values())


def test_select_experiments() -> None:
    assert ms.select_experiments(None, False) == list(ms.EXPERIMENTS)
    assert ms.select_experiments("swap, tps", False) == ["swap", "tps"]
    assert ms.select_experiments("swap", True) == ["prompts"]
    with pytest.raises(ValueError):
        ms.select_experiments("nope", False)


def test_unique_prefix_differs() -> None:
    assert ms.unique_prefix() != ms.unique_prefix()


async def test_prompts_build_offline_and_sizes_have_no_text() -> None:
    prompts = await ms.build_prompts()
    rows = ms.prompt_size_rows(prompts)
    names = {r["name"] for r in rows}
    assert any(n.startswith("coverage.analyse") for n in names)
    assert any(n.startswith("claims.claim_extract_documents") for n in names)
    assert "extraction.fields" in names
    assert all(r["est_tokens"] > 0 for r in rows)
    assert all(
        set(r)
        <= {
            "name",
            "flow",
            "model_role",
            "passages",
            "system_chars",
            "user_chars",
            "est_tokens",
            "est_tokens_is_estimate",
        }
        for r in rows
    )
