import re
from pathlib import Path

import pytest
from guidance_knowledge import (
    InMemoryStore,
    SourceError,
    chunk,
    ingest,
    load_sources,
    parse_source,
)
from guidance_knowledge.__main__ import main
from guidance_knowledge.chunking import split_children
from guidance_llm import FakeGateway

CORPUS = Path(__file__).resolve().parents[3] / "knowledge" / "synthetic"


def _doc(body: str, id_: str = "d1") -> str:
    return (
        f"---\nid: {id_}\ntitle: T\nversion: v1\nline_of_business: general\n"
        f"source_type: public_info\nlanguage: en\nstatus: synthetic\n---\n\n{body}\n"
    )


def _sentences(n: int, words: int = 10) -> str:
    return " ".join(" ".join(f"w{i}x" for i in range(words)) + "." for _ in range(n))


def test_corpus_loads_and_is_synthetic():
    docs = load_sources(CORPUS)
    assert 8 <= len(docs) <= 10
    assert len({d.id for d in docs}) == len(docs)
    for d in docs:
        assert d.status == "synthetic"
        assert d.source_type.value == "public_info"
        assert 150 <= len(d.body.split()) <= 400, d.id
        assert chunk(d), d.id


def test_corpus_has_no_invented_numeric_rules():
    pattern = re.compile(r"\d+\s*(days?|months?|%|percent)", re.IGNORECASE)
    for p in CORPUS.glob("*.md"):
        assert not pattern.search(p.read_text(encoding="utf-8")), p.name


def test_parse_errors():
    with pytest.raises(SourceError):
        parse_source("no front matter")
    with pytest.raises(SourceError):
        parse_source("---\nid: x\n---\nbody")


def test_short_section_is_one_child_with_stable_ids():
    doc = parse_source(_doc("## First Part\n\nOne short sentence.\n\n## Second\n\nAnother one."))
    cs = chunk(doc)
    assert [c.id for c in cs] == ["d1.first-part.1", "d1.second.1"]
    assert cs[0].parent_id == "d1.first-part"
    assert cs[0].parent_text == "One short sentence."
    assert chunk(doc) == cs


def test_long_section_splits_at_sentences_within_bounds():
    text = _sentences(60)  # 600 words
    parts = split_children(text)
    assert len(parts) == 2
    for p in parts:
        assert 120 <= len(p.split()) <= 300
        assert p.endswith(".")
    assert " ".join(parts) == text
    doc = parse_source(_doc(f"## Big\n\n{text}"))
    cs = chunk(doc)
    assert [c.id for c in cs] == ["d1.big.1", "d1.big.2"]
    assert {c.parent_id for c in cs} == {"d1.big"}


async def test_ingest_embeds_and_is_idempotent():
    docs = load_sources(CORPUS)
    store, gw = InMemoryStore(), FakeGateway()
    r1 = await ingest(docs, store, gw, batch_size=4)
    assert r1.sources == len(docs)
    assert r1.embedded == r1.chunks == len(store.rows)
    assert all(len(b) <= 4 for b in gw.embed_calls)
    row = next(iter(store.rows.values()))
    assert row.status == "synthetic" and len(row.embedding) == 8
    calls = len(gw.embed_calls)
    r2 = await ingest(docs, store, gw)
    assert (r2.embedded, r2.skipped) == (0, r1.chunks)
    assert len(gw.embed_calls) == calls


class AsyncStore(InMemoryStore):
    """Mirrors the Postgres store, whose methods are all coroutines."""

    async def upsert(self, rows):  # type: ignore[override]
        super().upsert(rows)

    async def delete_source(self, source_id):  # type: ignore[override]
        super().delete_source(source_id)

    async def content_hashes(self, source_id):  # type: ignore[override]
        return super().content_hashes(source_id)


async def test_ingest_works_with_async_store():
    docs = load_sources(CORPUS)
    store, gw = AsyncStore(), FakeGateway()
    r1 = await ingest(docs, store, gw)
    r2 = await ingest(docs, store, gw)
    assert r1.embedded == r1.chunks == len(store.rows)
    assert (r2.embedded, r2.skipped) == (0, r1.chunks)


async def test_changed_and_removed_content():
    store, gw = InMemoryStore(), FakeGateway()
    v1 = parse_source(_doc("## A\n\nFirst text.\n\n## B\n\nSecond text."))
    await ingest([v1], store, gw)
    v2 = parse_source(_doc("## A\n\nFirst text.\n\n## B\n\nSecond text changed."))
    r = await ingest([v2], store, gw)
    assert (r.embedded, r.skipped) == (1, 1)
    v3 = parse_source(_doc("## A\n\nFirst text."))
    r = await ingest([v3], store, gw)
    assert set(store.rows) == {"d1.a.1"}
    assert r.deleted_sources == 1


def test_cli_dry_run_and_store_required(capsys):
    assert main(["ingest", str(CORPUS), "--dry-run"]) == 0
    assert "chunks=" in capsys.readouterr().out
    assert main(["ingest", str(CORPUS)]) == 2
    assert "PassageStore is required" in capsys.readouterr().err
