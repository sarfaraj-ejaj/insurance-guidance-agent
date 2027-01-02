"""Which passages go to the model (Slice 10). No ranking, so no clause is lost to it."""

from guidance_domain import Passage, TermKind

from guidance_reasoning.expense_terms import clauses


def _relevant(passage: Passage) -> bool:
    for clause in clauses(passage.text):
        if clause.categories or clause.signals - {TermKind.cover}:
            return True
    # A general cover clause ("we cover hospitalisation expenses") names no category.
    norm = passage.text.casefold()
    return "cover" in norm and ("expense" in norm or "hospitali" in norm)


def select_passages(passages: list[Passage]) -> list[Passage]:
    """Passages with limit, exclusion, co-payment, deductible, category or cover words, in order."""
    return [p for p in passages if _relevant(p)]
