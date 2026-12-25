"""Slice 7 (E7m): throwaway speed measurements for the local Ollama setup. NOT a shipped feature.

This is a measurement tool that is never imported by any lib or app and lives outside every
package, so it may talk to Ollama's HTTP API directly (AGENTS.md rule 2 is about product code).
Fake data only (the repository's own fake policies). It prints and stores NUMBERS ONLY: no prompt,
no model output, no document text, no error message text (only error class names).

Experiments (``--only NAME[,NAME]``; default: all):
  prompts        prompt sizes (characters, estimated tokens) of the real coverage, claim and
                 extraction prompts. Offline, no model call. ``--prompts-only`` runs only this.
  prompt_tokens  real token counts for the same prompts (one call each with num_predict=1)
  swap           load time when alternating the small and the big chat model, and with bge-m3
  tps            tokens per second per model (decode) and prompt tokens per second (prefill)
  ctx            effect of num_ctx 2048/4096/8192 on load, prefill and total time, VRAM
  keepalive      effect of keep_alive (short, long, default) on residency and reload time
  parallel       1/2/3 concurrent requests against the server as configured (records the setting)

OLLAMA_NUM_PARALLEL is a server setting; this script cannot change it. Pass ``--num-parallel N``
to record what the server was started with. Run on mains power, one run at a time (shared GPU).
Experiments unload models first (``keep_alive: 0``) so they start cold; that evicts whatever
else was loaded.
"""

import argparse
import asyncio
import json
import math
import os
import secrets
import statistics
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SMALL_MODEL = "qwen3.5:4b"
BIG_MODEL = "llama3.1:8b"
EMBED_MODEL = "bge-m3"
CTX_VALUES = (2048, 4096, 8192)
CONCURRENCY = (1, 2, 3)
EXPERIMENTS = ("prompts", "prompt_tokens", "swap", "tps", "ctx", "keepalive", "parallel")
OFFLINE = ("prompts",)
CHARS_PER_TOKEN = 3.5  # ESTIMATE for English policy text; the real count comes from prompt_tokens
TRUNCATION_MARGIN = 0.98  # SLICE-7 D2: prompt_eval_count within 2 % of num_ctx counts as truncated
DEFAULT_OUT = ".data/speed_measurements.json"

# Only these keys of an Ollama response are ever kept. Nothing textual is among them.
_NUMBER_KEYS = (
    "load_duration",
    "prompt_eval_count",
    "prompt_eval_duration",
    "eval_count",
    "eval_duration",
    "total_duration",
)


# ---- pure helpers (unit tested) --------------------------------------------------------------


def est_tokens(chars: int) -> int:
    """Rough token estimate from a character count. An ESTIMATE, never a measurement."""
    return math.ceil(chars / CHARS_PER_TOKEN)


def ns_to_ms(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value // 1_000_000)


def tokens_per_second(count: object, duration_ns: object) -> float | None:
    """Tokens per second, or None when either number is missing or the duration is zero."""
    if isinstance(count, bool) or isinstance(duration_ns, bool):
        return None
    if not isinstance(count, (int, float)) or not isinstance(duration_ns, (int, float)):
        return None
    if duration_ns <= 0:
        return None
    return round(count / (duration_ns / 1e9), 2)


def prompt_truncated(prompt_eval_count: object, num_ctx: int) -> bool | None:
    """True when the prompt filled the context (Ollama then silently drops text). None = unknown."""
    if isinstance(prompt_eval_count, bool) or not isinstance(prompt_eval_count, (int, float)):
        return None
    return prompt_eval_count >= num_ctx * TRUNCATION_MARGIN


def summarise(values: list[float]) -> dict[str, float | int] | None:
    """n / min / p50 / max of a list of numbers; None for an empty list."""
    if not values:
        return None
    return {
        "n": len(values),
        "min": round(min(values), 3),
        "p50": round(statistics.median(values), 3),
        "max": round(max(values), 3),
    }


def speedup(sequential_s: float, concurrent_s: float) -> float | None:
    """How many times faster the concurrent run finished the same work (>1 = faster)."""
    if sequential_s <= 0 or concurrent_s <= 0:
        return None
    return round(sequential_s / concurrent_s, 2)


def numbers_only(data: dict[str, Any], wall_ms: int) -> dict[str, Any]:
    """The timing record of one Ollama response: ms and counts only, never any text."""
    rec: dict[str, Any] = {"wall_ms": wall_ms}
    for key in _NUMBER_KEYS:
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            rec[key.replace("_duration", "_ms")] = None
        elif key.endswith("_duration"):
            rec[key.replace("_duration", "_ms")] = ns_to_ms(value)
        else:
            rec[key] = int(value)
    rec["decode_tps"] = tokens_per_second(data.get("eval_count"), data.get("eval_duration"))
    rec["prefill_tps"] = tokens_per_second(
        data.get("prompt_eval_count"), data.get("prompt_eval_duration")
    )
    return rec


def select_experiments(only: str | None, prompts_only: bool) -> list[str]:
    """Experiment names to run. ``prompts_only`` wins; unknown names raise ValueError."""
    if prompts_only:
        return list(OFFLINE)
    if not only:
        return list(EXPERIMENTS)
    names = [n.strip() for n in only.split(",") if n.strip()]
    bad = [n for n in names if n not in EXPERIMENTS]
    if bad:
        raise ValueError(f"unknown experiment(s): {', '.join(bad)}; choose from {EXPERIMENTS}")
    return names


def unique_prefix() -> str:
    """A random marker so Ollama's prompt-prefix cache cannot make a prefill look free."""
    return f"[run {secrets.token_hex(4)}]\n"


# ---- real prompts from fake documents (no model call) -----------------------------------------

Messages = list[dict[str, str]]


def _tokens(text: str) -> set[str]:
    import re

    return {w[:5] for w in re.findall(r"[a-z]+", text.casefold()) if len(w) > 3}


class _OverlapRetriever:
    """In-memory stand-in for the vector store: ranks fake passages by word overlap."""

    def __init__(self, passages: list[Any]) -> None:
        self.passages = passages

    async def search(self, user_id: str, query: str, **kw: Any) -> list[Any]:
        ids = kw.get("document_ids")
        k = int(kw.get("k", 5))
        q = _tokens(query)
        pool = [p for p in self.passages if ids is None or p.source_id in ids]
        ranked = sorted(pool, key=lambda p: -len(q & _tokens(p.text)))
        return [p.model_copy(update={"score": 0.0328}) for p in ranked[:k]]


def _passages_of(pages: list[str], doc_id: str) -> list[Any]:
    from guidance_ingestion import segment_clauses
    from guidance_ingestion.extract import ExtractedDocument, PageText
    from guidance_orchestration.private_passages import row_to_passage

    doc = ExtractedDocument([PageText(i + 1, t) for i, t in enumerate(pages)])
    return [
        row_to_passage(
            {
                "id": f"{doc_id}:{c.id}",
                "document_id": doc_id,
                "page": c.page,
                "heading": c.heading,
                "text": c.text,
            }
        )
        for c in segment_clauses(doc)
    ]


def _msgs(system: str, user: str) -> Messages:
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


async def build_prompts() -> list[dict[str, Any]]:
    """Every entry: name, flow, model_role, messages (kept in memory only), schema."""
    from guidance_domain import ClaimType
    from guidance_ingestion.claim_fakes import claim_policy
    from guidance_ingestion.coverage_fakes import coverage_policy
    from guidance_ingestion.extract import ExtractedDocument, PageText
    from guidance_ingestion.fields import DEFAULT_MAX_CHARS, DEFAULT_MAX_PAGES
    from guidance_ingestion.fields import _prompt as extract_prompt
    from guidance_ingestion.fields import _schema as extract_schema
    from guidance_orchestration import claims
    from guidance_orchestration.chat import _question_block
    from guidance_orchestration.private_chat import (
        PRIVATE_RETRIEVE_K,
        _analyse_user,
    )
    from guidance_orchestration.private_prompts import load_private_prompt
    from guidance_orchestration.prompts import load_prompt
    from guidance_reasoning.claim_catalogue import GROUPS, topics_for

    out: list[dict[str, Any]] = []

    def add(name: str, flow: str, role: str, messages: Messages, schema: Any, **extra: Any) -> None:
        out.append(
            {
                "name": name,
                "flow": flow,
                "role": role,
                "messages": messages,
                "schema": schema,
                **extra,
            }
        )

    # Coverage chat (private): classify, rewrite on the small model; analyse on the big one.
    cov = coverage_policy("standard_health", 0)
    question = cov.questions[0].text
    for pname in ("classify", "rewrite"):
        p = load_prompt(pname)
        add(
            f"coverage.{pname}.{p.version}",
            "coverage",
            "small",
            _msgs(p.text, _question_block(question)),
            p.schema,
        )
    retriever = _OverlapRetriever(_passages_of(cov.pages, "doc-fake"))
    found = await retriever.search("u", question, k=PRIVATE_RETRIEVE_K)
    p = load_private_prompt("analyse")
    add(
        f"coverage.analyse.{p.version}",
        "coverage",
        "big",
        _msgs(p.text, _analyse_user(question, found)),
        p.schema,
        passages=len(found),
    )

    # Claim checklist: three groups, for three fake policies of different size.
    for variant in ("standard", "ambiguous_anchor", "schedule_only"):
        pol = claim_policy(variant, 0)
        rt = _OverlapRetriever(_passages_of(pol.pages, "doc-fake"))
        deps: Any = claims.ClaimDeps(gateway=None, retriever=rt, knowledge=None)  # type: ignore[arg-type]
        by_group: dict[str, list[Any]] = {}
        for t in topics_for(ClaimType.cashless):
            by_group.setdefault(t.group, []).append(t)
        for group in GROUPS:
            topics = by_group.get(group)
            if not topics:
                continue
            passages = await claims._retrieve(deps, "u", topics, ["doc-fake"])
            if not passages:
                continue
            prompt = claims._prompt_for(group, topics)
            add(
                f"claims.{prompt.name}.{prompt.version}.{variant}",
                "claims",
                "big",
                _msgs(prompt.text, claims._user_message(topics, passages)),
                prompt.schema,
                passages=len(passages),
            )

    # Field extraction on upload: first 3 pages, 12,000 characters at most.
    pol = claim_policy("standard", 0)
    doc = ExtractedDocument([PageText(i + 1, t) for i, t in enumerate(pol.pages)])
    msgs = [
        {"role": m.role, "content": m.content}
        for m in extract_prompt(doc, DEFAULT_MAX_PAGES, DEFAULT_MAX_CHARS)
    ]
    add("extraction.fields", "extraction", "big", msgs, extract_schema())
    return out


def prompt_size_rows(prompts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sizes only: characters and estimated tokens. Never the text."""
    rows = []
    for p in prompts:
        sys_c = sum(len(m["content"]) for m in p["messages"] if m["role"] == "system")
        usr_c = sum(len(m["content"]) for m in p["messages"] if m["role"] != "system")
        rows.append(
            {
                "name": p["name"],
                "flow": p["flow"],
                "model_role": p["role"],
                "passages": p.get("passages"),
                "system_chars": sys_c,
                "user_chars": usr_c,
                "est_tokens": est_tokens(sys_c + usr_c),
                "est_tokens_is_estimate": True,
            }
        )
    return rows


# ---- Ollama access ---------------------------------------------------------------------------


class Ollama:
    """Thin client. Every method returns numbers; content and error text are discarded."""

    def __init__(self, base_url: str, timeout_s: float) -> None:
        import httpx

        self.base_url = base_url.rstrip("/")
        self.client = httpx.AsyncClient(timeout=timeout_s)

    async def aclose(self) -> None:
        await self.client.aclose()

    async def version(self) -> str | None:
        r = await self.client.get(f"{self.base_url}/api/version")
        v = r.json().get("version") if r.status_code == 200 else None
        return v if isinstance(v, str) else None

    async def ps(self) -> list[dict[str, Any]]:
        r = await self.client.get(f"{self.base_url}/api/ps")
        rows = r.json().get("models", []) if r.status_code == 200 else []
        return [
            {
                "model": m.get("name"),
                "size_mb": int(m.get("size", 0)) // 1_000_000,
                "vram_mb": int(m.get("size_vram", 0)) // 1_000_000,
                "context_length": m.get("context_length"),
            }
            for m in rows
            if isinstance(m, dict)
        ]

    async def unload_all(self) -> None:
        for m in await self.ps():
            await self.client.post(
                f"{self.base_url}/api/generate", json={"model": m["model"], "keep_alive": 0}
            )
        for _ in range(30):  # wait until Ollama reports nothing resident
            if not await self.ps():
                return
            await asyncio.sleep(0.5)

    async def chat(
        self,
        model: str,
        messages: Messages,
        *,
        schema: dict[str, Any] | None = None,
        think: bool = False,
        num_predict: int | None = None,
        num_ctx: int | None = None,
        keep_alive: str | int | None = None,
    ) -> dict[str, Any]:
        options: dict[str, Any] = {"temperature": 0, "seed": 0}
        if num_predict is not None:
            options["num_predict"] = num_predict
        if num_ctx is not None:
            options["num_ctx"] = num_ctx
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "think": think,
            "options": options,
        }
        if schema is not None:
            body["format"] = schema
        if keep_alive is not None:
            body["keep_alive"] = keep_alive
        start = time.perf_counter()
        r = await self.client.post(f"{self.base_url}/api/chat", json=body)
        wall = int((time.perf_counter() - start) * 1000)
        if r.status_code != 200:
            return {"wall_ms": wall, "http_status": r.status_code}
        return numbers_only(r.json(), wall)

    async def embed(self, model: str, texts: list[str]) -> dict[str, Any]:
        start = time.perf_counter()
        r = await self.client.post(
            f"{self.base_url}/api/embed", json={"model": model, "input": texts}
        )
        wall = int((time.perf_counter() - start) * 1000)
        if r.status_code != 200:
            return {"wall_ms": wall, "http_status": r.status_code}
        data = r.json()
        return {
            "wall_ms": wall,
            "load_ms": ns_to_ms(data.get("load_duration")),
            "total_ms": ns_to_ms(data.get("total_duration")),
        }


class Ctx:
    """What the experiments share."""

    def __init__(
        self, api: Ollama, prompts: list[dict[str, Any]], args: argparse.Namespace
    ) -> None:
        self.api = api
        self.prompts = prompts
        self.small: str = args.small_model
        self.big: str = args.big_model
        self.embed: str = args.embed_model
        self.repeats: int = args.repeats

    def prompt(self, name_start: str) -> dict[str, Any]:
        return next(p for p in self.prompts if p["name"].startswith(name_start))

    def model_of(self, role: str) -> str:
        return self.small if role == "small" else self.big


def _tiny() -> Messages:
    return _msgs("Reply with one short word.", "ok?")


def _uniq(messages: Messages) -> Messages:
    """The same messages with a unique marker in front, to defeat the prefix cache."""
    first = dict(messages[0])
    first["content"] = unique_prefix() + first["content"]
    return [first, *messages[1:]]


def _brief(rec: dict[str, Any]) -> dict[str, Any]:
    keys = ("wall_ms", "load_ms", "prompt_eval_count", "prompt_eval_ms", "eval_count", "eval_ms")
    return {k: rec.get(k) for k in keys if k in rec}


# ---- experiments -----------------------------------------------------------------------------


async def exp_prompt_tokens(c: Ctx) -> dict[str, Any]:
    """Real prompt token counts: one call with num_predict=1 per prompt, warm model per role."""
    rows = []
    for role in ("small", "big"):
        model = c.model_of(role)
        await c.api.unload_all()
        await c.api.chat(model, _tiny(), num_predict=1)  # load once
        for p in (q for q in c.prompts if q["role"] == role):
            rec = await c.api.chat(
                model,
                _uniq(p["messages"]),
                num_predict=1,
                num_ctx=8192,
                think=False,
            )
            rows.append(
                {
                    "name": p["name"],
                    "model": model,
                    "prompt_tokens": rec.get("prompt_eval_count"),
                    "prompt_eval_ms": rec.get("prompt_eval_ms"),
                    "prefill_tps": rec.get("prefill_tps"),
                    "num_ctx_used": 8192,
                    "note": "marker adds a few tokens; count is a lower bound if prefix-cached",
                }
            )
    return {"rows": rows}


async def exp_swap(c: Ctx) -> dict[str, Any]:
    """Load time when alternating models; the cost of one model evicting the other."""
    api, rounds = c.api, max(c.repeats, 2)

    async def step(kind: str, model: str) -> dict[str, Any]:
        rec = (
            await api.embed(model, ["fake text"])
            if kind == "embed"
            else await api.chat(model, _tiny(), num_predict=4)
        )
        resident = [m["model"] for m in await api.ps()]
        return {"kind": kind, "model": model, **_brief(rec), "resident_after": resident}

    await api.unload_all()
    alternating: list[dict[str, Any]] = [await step("chat", c.small)]  # cold load
    for _ in range(rounds):
        for model in (c.big, c.small):
            alternating.append(await step("chat", model))
    await api.unload_all()
    with_embed: list[dict[str, Any]] = [await step("chat", c.small)]
    for _ in range(rounds):
        for kind, model in (
            ("embed", c.embed),
            ("chat", c.big),
            ("embed", c.embed),
            ("chat", c.small),
            ("embed", c.embed),
        ):
            with_embed.append(await step(kind, model))
    loads_chat = [r["load_ms"] for r in alternating[1:] if isinstance(r.get("load_ms"), int)]
    return {
        "alternating_small_big": alternating,
        "alternating_with_embed": with_embed,
        "alternating_load_ms": summarise([float(x) for x in loads_chat]),
    }


async def exp_tps(c: Ctx) -> dict[str, Any]:
    """Decode tokens/s per model (fixed long generation) and prefill tokens/s (real prompt)."""
    ask = _msgs("You write plain lists.", "List the numbers from 1 to 400 separated by commas.")
    out: dict[str, Any] = {}
    for role, prefill_name in (("small", "coverage.classify"), ("big", "coverage.analyse")):
        model = c.model_of(role)
        await c.api.unload_all()
        cold = await c.api.chat(model, ask, num_predict=200, num_ctx=4096)
        decode, prefill = [], []
        for _ in range(c.repeats):
            r = await c.api.chat(model, ask, num_predict=200, num_ctx=4096)
            if isinstance(r.get("decode_tps"), float):
                decode.append(r["decode_tps"])
            real = await c.api.chat(
                model, _uniq(c.prompt(prefill_name)["messages"]), num_predict=1, num_ctx=8192
            )
            if isinstance(real.get("prefill_tps"), float):
                prefill.append(real["prefill_tps"])
        out[role] = {
            "model": model,
            "cold_call": _brief(cold),
            "decode_tps": summarise(decode),
            "prefill_tps": summarise(prefill),
        }
    return out


async def exp_ctx(c: Ctx) -> dict[str, Any]:
    """The same real prompt at num_ctx 2048/4096/8192, cold then warm, per role."""
    out: dict[str, Any] = {}
    for role, name in (("small", "coverage.classify"), ("big", "claims.claim_extract_documents")):
        model = c.model_of(role)
        prompt = c.prompt(name)
        rows = []
        for num_ctx in CTX_VALUES:
            await c.api.unload_all()
            cold = await c.api.chat(
                model,
                _uniq(prompt["messages"]),
                schema=prompt["schema"],
                num_predict=64,
                num_ctx=num_ctx,
            )
            ps = await c.api.ps()
            warm = await c.api.chat(
                model,
                _uniq(prompt["messages"]),
                schema=prompt["schema"],
                num_predict=64,
                num_ctx=num_ctx,
            )
            rows.append(
                {
                    "num_ctx": num_ctx,
                    "cold": _brief(cold),
                    "warm": _brief(warm),
                    "prompt_truncated": prompt_truncated(warm.get("prompt_eval_count"), num_ctx),
                    "resident_mb": [
                        {"model": m["model"], "size_mb": m["size_mb"], "vram_mb": m["vram_mb"]}
                        for m in ps
                    ],
                }
            )
        out[role] = {"model": model, "prompt": name, "rows": rows}
    return out


async def exp_keepalive(c: Ctx, wait_s: float = 8.0) -> dict[str, Any]:
    """Does the model stay loaded after ``wait_s`` for keep_alive 3s / 30m / unset?"""
    rows = []
    for label, keep in (("3s", "3s"), ("30m", "30m"), ("default", None)):
        await c.api.unload_all()
        first = await c.api.chat(c.big, _tiny(), num_predict=4, keep_alive=keep)
        await asyncio.sleep(wait_s)
        resident = any(m["model"] == c.big for m in await c.api.ps())
        second = await c.api.chat(c.big, _tiny(), num_predict=4, keep_alive=keep)
        rows.append(
            {
                "keep_alive": label,
                "wait_s": wait_s,
                "resident_after_wait": resident,
                "first": _brief(first),
                "second": _brief(second),
            }
        )
    await c.api.unload_all()
    return {"rows": rows}


async def exp_parallel(c: Ctx, num_parallel: int | None) -> dict[str, Any]:
    """1/2/3 concurrent real claim requests vs the same number one after another."""
    prompt = c.prompt("claims.claim_extract_documents")
    await c.api.unload_all()
    await c.api.chat(c.big, _tiny(), num_predict=1, num_ctx=8192)  # warm, same ctx as the runs

    async def one() -> dict[str, Any]:
        return await c.api.chat(
            c.big,
            _uniq(prompt["messages"]),
            schema=prompt["schema"],
            num_predict=200,
            num_ctx=8192,
        )

    rows = []
    for n in CONCURRENCY:
        seq_start = time.perf_counter()
        seq = [await one() for _ in range(n)]
        seq_s = time.perf_counter() - seq_start
        par_start = time.perf_counter()
        par = await asyncio.gather(*(one() for _ in range(n)))
        par_s = time.perf_counter() - par_start
        tokens = sum(int(r.get("eval_count") or 0) for r in par)
        rows.append(
            {
                "concurrent": n,
                "sequential_s": round(seq_s, 2),
                "concurrent_s": round(par_s, 2),
                "speedup": speedup(seq_s, par_s),
                "aggregate_tps": round(tokens / par_s, 2) if par_s > 0 else None,
                "per_request_wall_ms": [r.get("wall_ms") for r in par],
                "per_request_eval_tps": [r.get("decode_tps") for r in par],
                "sequential_wall_ms": [r.get("wall_ms") for r in seq],
                "resident": await c.api.ps(),
            }
        )
    return {"server_num_parallel_declared": num_parallel, "rows": rows}


# ---- driver ----------------------------------------------------------------------------------


def _print_prompt_table(rows: list[dict[str, Any]]) -> None:
    print(f"{'prompt':48} {'sys':>6} {'user':>7} {'est_tok':>8} {'passages':>8}")
    for r in rows:
        print(
            f"{r['name']:48} {r['system_chars']:>6} {r['user_chars']:>7} "
            f"{r['est_tokens']:>8} {str(r['passages'] or '-'):>8}"
        )


async def run(args: argparse.Namespace) -> dict[str, Any]:
    names = select_experiments(args.only, args.prompts_only)
    report: dict[str, Any] = {
        "started": datetime.now(UTC).isoformat(timespec="seconds"),
        "base_url": args.base_url,
        "experiments": names,
        "models": {"small": args.small_model, "big": args.big_model, "embed": args.embed_model},
        "power_note": args.power_note,
        "fake_data_only": True,
        "numbers_only": True,
    }
    prompts = await build_prompts()
    rows = prompt_size_rows(prompts)
    if "prompts" in names:
        report["prompts"] = rows
        _print_prompt_table(rows)
    online = [n for n in names if n not in OFFLINE]
    if not online:
        return report

    api = Ollama(args.base_url, args.timeout_s)
    try:
        report["ollama_version"] = await api.version()
        report["resident_at_start"] = await api.ps()
        ctx = Ctx(api, prompts, args)
        table: dict[str, Callable[[], Awaitable[dict[str, Any]]]] = {
            "prompt_tokens": lambda: exp_prompt_tokens(ctx),
            "swap": lambda: exp_swap(ctx),
            "tps": lambda: exp_tps(ctx),
            "ctx": lambda: exp_ctx(ctx),
            "keepalive": lambda: exp_keepalive(ctx),
            "parallel": lambda: exp_parallel(ctx, args.num_parallel),
        }
        for name in online:
            began = time.perf_counter()
            try:
                report[name] = await table[name]()
            except Exception as exc:  # class name only: error text could carry request data
                report[name] = {"error": type(exc).__name__}
            report.setdefault("seconds", {})[name] = round(time.perf_counter() - began, 1)
            print(f"[{name}] done in {report['seconds'][name]} s")
    finally:
        await api.aclose()
    return report


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--only", help=f"comma list of: {', '.join(EXPERIMENTS)}")
    p.add_argument("--prompts-only", action="store_true", help="offline prompt sizes; no Ollama")
    p.add_argument(
        "--base-url", default=os.environ.get("GUIDANCE_OLLAMA_BASE_URL", "http://localhost:11434")
    )
    p.add_argument("--small-model", default=SMALL_MODEL)
    p.add_argument("--big-model", default=BIG_MODEL)
    p.add_argument("--embed-model", default=EMBED_MODEL)
    p.add_argument("--repeats", type=int, default=3, help="repeats per measurement (default 3)")
    p.add_argument("--timeout-s", type=float, default=300.0)
    p.add_argument(
        "--num-parallel",
        type=int,
        default=None,
        help="OLLAMA_NUM_PARALLEL the server was started with (recorded, not set)",
    )
    p.add_argument("--power-note", default="unrecorded", help="e.g. mains / battery")
    p.add_argument("--out", default=DEFAULT_OUT, help="JSON report path")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = asyncio.run(run(args))
    except ValueError as exc:  # bad --only
        print(f"error: {exc}", file=sys.stderr)
        return 2
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"report written to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
