"""Invented text only: the regulator here does not exist."""

from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

import pytest
import yaml
from guidance_domain import TemporalBasis
from guidance_knowledge import (
    RegClause,
    content_hash_version,
    regulation_passage_ids,
    segment_regulation,
)

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = Path(__file__).parent / "fixtures" / "fictional_claims_regulations.txt"


def _pages() -> list[tuple[int, str]]:
    return list(enumerate(FIXTURE.read_text(encoding="utf-8").split("\f"), start=1))


def _words(texts: list[str]) -> list[str]:
    return " ".join(texts).split()


def test_splits_on_clause_numbers_and_chapter_headings():
    got = [(c.clause_ref, c.page, c.heading) for c in segment_regulation(_pages())]
    one, two = "CHAPTER I PRELIMINARY", "CHAPTER II - CLAIMS"
    assert got == [
        (None, 1, None),
        ("1", 1, one),
        ("2", 1, one),
        ("3", 1, two),
        ("3.1", 1, two),
        ("3.2", 1, two),
        ("3.2", 2, two),  # continuation: same clause, its own page
        ("3.3", 2, two),
        ("Annexure I, 1", 2, "Annexure I"),
    ]


def test_sub_items_stay_with_their_clause():
    by_ref = {(c.clause_ref, c.page): c.text for c in segment_regulation(_pages())}
    assert '(b) "claimant"' in by_ref[("2", 1)]
    assert "2. The name of the desk" in by_ref[("3.2", 1)]


def test_never_drops_or_reorders_text():
    clauses = segment_regulation(_pages())
    assert _words([c.text for c in clauses]) == _words([t for _, t in _pages()])


def test_unnumbered_text_falls_back_to_page_chunks():
    pages = [(4, "An invented notice.\nWith no numbering."), (5, "  \n"), (7, "More of it.")]
    assert segment_regulation(pages) == [
        RegClause(None, 4, None, "An invented notice.\nWith no numbering."),
        RegClause(None, 7, None, "More of it."),
    ]
    assert segment_regulation([]) == []


def test_heading_with_nothing_after_it_is_kept():
    assert segment_regulation([(1, "CHAPTER IX")]) == [
        RegClause(None, 1, "CHAPTER IX", "CHAPTER IX")
    ]


@pytest.mark.parametrize(
    "line",
    [
        "1.5 lakh invented rupees is the limit.",
        "2024. The year wrapped onto a new line.",
        "Schedule I of the policy lists the benefits.",
        "15 days after that",
    ],
)
def test_wrapped_lines_are_not_new_clauses(line: str):
    got = segment_regulation([(1, f"4. The limit is\n{line}")])
    assert [c.clause_ref for c in got] == ["4"]


def test_numbering_restarts_after_a_contents_list():
    pages = [(1, "1. Short title\n2. Claims\n3. Queries"), (2, "1. Short title.\n2. Claims.")]
    assert [c.clause_ref for c in segment_regulation(pages)] == ["1", "2", "3", "1", "2"]


def test_long_clause_is_split_without_losing_words():
    line = " ".join(["word"] * 40) + "."
    text = "7. Long clause.\n" + "\n".join([line] * 20) + "\n" + " ".join(["run"] * 700)
    got = segment_regulation([(1, text)])
    assert len(got) > 1
    assert {c.clause_ref for c in got} == {"7"}
    assert all(len(c.text.split()) <= 300 for c in got)
    assert _words([c.text for c in got]) == text.split()


def test_passage_ids_include_the_version_and_are_unique():
    clauses = segment_regulation(_pages())
    ids = regulation_passage_ids("fic-claims", "v2", clauses)
    assert ids[0] == "fic-claims.v2.p1.1"
    assert ids[5:7] == ["fic-claims.v2.3-2.1", "fic-claims.v2.3-2.2"]
    assert ids[-1] == "fic-claims.v2.annexure-i-1.1"
    assert len(set(ids)) == len(ids)


@dataclass(frozen=True)
class _Row:
    text: str
    effective_from: date | None = None


META = {
    "file_sha256": "0" * 64,
    "effective_from": date(2030, 1, 1),
    "temporal_basis": TemporalBasis.current,
}


def test_content_hash_is_stable_across_key_order_and_row_types():
    rows = [_Row("a"), _Row("b", date(2030, 2, 1))]
    first = content_hash_version(META, rows)
    assert len(first) == 64
    assert content_hash_version(dict(reversed(list(META.items()))), rows) == first
    as_dicts = [
        {"effective_from": None, "text": "a"},
        {"text": "b", "effective_from": date(2030, 2, 1)},
    ]
    assert content_hash_version(META, as_dicts) == first


def test_content_hash_changes_with_any_change():
    rows = [_Row("a"), _Row("b")]
    base = content_hash_version(META, rows)
    changed = [
        content_hash_version({**META, "file_sha256": "1" * 64}, rows),
        content_hash_version({**META, "effective_from": None}, rows),
        content_hash_version(META, [replace(rows[0], text="a "), rows[1]]),
        content_hash_version(META, rows[:1]),
        content_hash_version(META, rows[::-1]),
        content_hash_version(META, [*rows, _Row("")]),
    ]
    assert base not in changed
    assert len(set(changed)) == len(changed)


def test_content_hash_accepts_clauses_and_rejects_unknown_types():
    assert content_hash_version(META, segment_regulation(_pages()))
    with pytest.raises(TypeError):
        content_hash_version({"blob": object()}, [])


def test_source_register_holds_metadata_only():
    path = ROOT / "knowledge" / "regulatory" / "sources.yaml"
    sources = yaml.safe_load(path.read_text(encoding="utf-8"))["sources"]
    ids = [s["id"] for s in sources]
    assert len(set(ids)) == len(ids) >= 5
    for s in sources:
        assert s["title"] and s["publisher"] and s["licence_note"], s["id"]
        assert s["official_url"] is None or s["official_url"].startswith("https://")
        assert s["load_status"] in {"candidate", "hold", "do_not_ingest"}
        for key in ("reference_no", "issued_on", "effective_from"):
            # nothing was checked against an official file yet
            assert s[key]["verified"] is False, (s["id"], key)
        for f in s["files"]:
            assert f["sha256"] == "", s["id"]
