from guidance_domain import Passage, SourceType
from guidance_llm import FakeGateway
from guidance_retrieval import Filters, InMemoryIndex, Retriever, trim_passage, trim_text

TEXT = (
    "This policy covers hospital stays. Pre-existing diseases have a waiting period of 36 months. "
    "Maternity cover starts after 24 months. Claims must be filed within 30 days of discharge. "
    "Dental treatment is excluded. Cosmetic surgery is not covered."
)


def P(text: str) -> Passage:
    return Passage(id="p", source_id="s", title="t", text=text, source_type=SourceType.public_info)


def test_short_text_unchanged() -> None:
    assert trim_text("One sentence. Two.", "sentence", max_chars=500) == "One sentence. Two."


def test_window_around_best_sentence_is_verbatim() -> None:
    out = trim_text(TEXT, "maternity waiting months", max_chars=140, neighbours=1)
    assert out in TEXT
    assert "Maternity cover starts after 24 months." in out
    assert "Dental" not in out
    assert out.startswith("This policy")
    assert out.endswith(".")


def test_never_cuts_inside_sentence_and_shrinks_to_fit() -> None:
    out = trim_text(TEXT, "dental", max_chars=60, neighbours=2)
    assert out == "Dental treatment is excluded."  # neighbours dropped until it fits


def test_long_best_sentence_kept_whole() -> None:
    long = "Alpha " * 100 + "ends here. Other bit."
    out = trim_text(long, "alpha", max_chars=50)
    assert out == ("Alpha " * 100 + "ends here.")


def test_no_match_uses_start_and_is_deterministic() -> None:
    a = trim_text(TEXT, "zzzz qqqq", max_chars=100)
    assert a == trim_text(TEXT, "zzzz qqqq", max_chars=100)
    assert TEXT.startswith(a)


def test_trim_passage_keeps_stored_passage() -> None:
    p = P(TEXT)
    t = trim_passage(p, "dental", max_chars=60)
    assert t.passage is p and t.passage.text == TEXT
    assert t.text in TEXT and t.text != TEXT


def test_empty_and_multiline() -> None:
    assert trim_text("", "x") == ""
    out = trim_text("Line one\nLine two has fee\nLine three\n" * 20, "fee", max_chars=60)
    assert out in ("Line one\nLine two has fee\nLine three\n" * 20)


async def test_search_many_batches_embedding_in_order() -> None:
    gw = FakeGateway(dim=8)
    idx = InMemoryIndex()
    docs = [P("deductible amount"), P("cashless hospital").model_copy(update={"id": "q"})]
    for d, e in zip(docs, await gw.embed([d.text for d in docs]), strict=True):
        idx.add(d, e)
    gw.embed_calls.clear()
    r = Retriever(idx, gw)
    out = await r.search_many(["cashless hospital", "deductible amount"], filters=Filters(), k=1)
    assert len(gw.embed_calls) == 1 and gw.embed_calls[0] == [
        "cashless hospital",
        "deductible amount",
    ]
    assert [x.passages[0].id for x in out] == ["q", "p"]
    assert await r.search_many([], k=3) == []
