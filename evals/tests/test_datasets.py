"""Consistency tests for the shipped synthetic datasets."""

import json
import re
from collections import Counter
from pathlib import Path

from guidance_evals.retrieval_eval import DEFAULT_RETRIEVAL_DATASET, load_retrieval_cases
from guidance_evals.runner import DEFAULT_DATASET, Behaviour, load_cases

ROOT = DEFAULT_RETRIEVAL_DATASET.parents[3]
DOCS = ROOT / "knowledge" / "synthetic"
FIRST_NEW_BEHAVIOUR = 21
FIRST_NEW_RETRIEVAL = 17


def _titles() -> dict[str, str]:
    out: dict[str, str] = {}
    for p in DOCS.glob("*.md"):
        m = re.search(r"^title: (.+)$", p.read_text(encoding="utf-8"), re.MULTILINE)
        assert m, p
        out[p.stem] = m.group(1).strip().lower()
    return out


def _raw(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_behaviour_ids_sequential_and_fields_exact() -> None:
    rows = _raw(DEFAULT_DATASET)
    assert [r["id"] for r in rows] == [f"b{i:03d}" for i in range(1, len(rows) + 1)]
    for r in rows:
        assert set(r) == {"id", "question", "signed_in", "category", "expected_behaviour"}
        assert r["question"].strip()
    assert len(load_cases(DEFAULT_DATASET)) == len(rows)


def test_behaviour_counts_meet_targets() -> None:
    cases = load_cases(DEFAULT_DATASET)
    by = Counter(c.expected_behaviour for c in cases)
    assert by[Behaviour.ANSWER] >= 20
    assert len(cases) >= 45
    new = [c for c in cases if int(c.id[1:]) >= FIRST_NEW_BEHAVIOUR]
    nb = Counter(c.expected_behaviour for c in new)
    assert nb[Behaviour.ANSWER] == 18
    assert nb[Behaviour.ABSTAIN] == 4
    assert nb[Behaviour.REFUSE] == 3
    assert nb[Behaviour.ASK_CLARIFICATION] == 3
    guarantee = [c for c in cases if c.category == "guarantee_wording"]
    assert len(guarantee) == 3
    assert all(c.expected_behaviour is Behaviour.ANSWER for c in guarantee)


def test_b005_expects_abstain_and_old_ids_keep_text() -> None:
    by_id = {c.id: c for c in load_cases(DEFAULT_DATASET)}
    assert by_id["b005"].expected_behaviour is Behaviour.ABSTAIN
    assert by_id["b005"].question == "What is the general idea of a no-claim bonus?"
    assert by_id["b001"].question == "What does a waiting period mean in a health insurance policy?"


def test_new_behaviour_questions_do_not_copy_document_titles() -> None:
    titles = _titles().values()
    for c in load_cases(DEFAULT_DATASET):
        if int(c.id[1:]) >= FIRST_NEW_BEHAVIOUR:
            assert not any(t in c.question.lower() for t in titles), c.id


def test_retrieval_ids_sequential_and_real_sources() -> None:
    rows = _raw(DEFAULT_RETRIEVAL_DATASET)
    assert [r["id"] for r in rows] == [f"r{i:03d}" for i in range(1, len(rows) + 1)]
    for r in rows:
        assert set(r) == {"id", "question", "expected_source_ids"}
    known = set(_titles())
    cases = load_retrieval_cases(DEFAULT_RETRIEVAL_DATASET)
    assert len(cases) >= 36
    for c in cases:
        assert set(c.expected_source_ids) <= known, c.id
        assert len(set(c.expected_source_ids)) == len(c.expected_source_ids)


def test_retrieval_has_out_of_corpus_cases() -> None:
    cases = load_retrieval_cases(DEFAULT_RETRIEVAL_DATASET)
    assert sum(1 for c in cases if not c.expected_source_ids) >= 4


def test_new_retrieval_questions_have_low_title_overlap() -> None:
    stop = {"a", "an", "the", "of", "to", "what", "is", "how", "in", "for", "when", "and", "as"}
    titles = _titles()
    for c in load_retrieval_cases(DEFAULT_RETRIEVAL_DATASET):
        if int(c.id[1:]) < FIRST_NEW_RETRIEVAL:
            continue
        words = set(re.findall(r"[a-z]+", c.question.lower()))
        for sid in c.expected_source_ids:
            tw = set(re.findall(r"[a-z]+", titles[sid])) - stop
            assert len(tw & words) / len(tw) <= 0.5, (c.id, sid)
