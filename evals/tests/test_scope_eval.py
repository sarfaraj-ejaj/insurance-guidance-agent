from guidance_evals.library_corpus import QUESTIONS
from guidance_evals.scope_eval import LABELS, load_scope, private_expected


def test_both_splits_cover_every_outcome_that_matters() -> None:
    rows = load_scope()
    assert len({r["id"] for r in rows}) == len(rows)
    for split in ("dev", "heldout"):
        seen = {r["expected"] for r in rows if r["split"] == split}
        assert seen == set(LABELS)


def test_no_question_copies_the_library_eval() -> None:
    assert not {r["question"] for r in load_scope()} & {q.text for q in QUESTIONS}


def test_signed_in_account_questions_go_on_to_the_documents() -> None:
    assert private_expected("sign_in") == "searched"
    assert private_expected("out_of_scope") == "out_of_scope"
