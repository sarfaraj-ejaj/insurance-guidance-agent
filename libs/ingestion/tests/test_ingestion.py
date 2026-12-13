from io import BytesIO

import pytest
from guidance_ingestion import (
    FIELD_NAMES,
    NoTextLayer,
    UnreadableDocument,
    extract_fields,
    extract_text,
    segment_clauses,
)
from guidance_ingestion.testing import fake_policy_pdf, fake_policy_truth
from guidance_ingestion.text import normalize
from guidance_llm import FakeGateway, GatewayError, Task
from pypdf import PdfWriter

PDF = "application/pdf"


def _doc(seed: int):
    return extract_text(fake_policy_pdf(seed), PDF)


def _reply(seed: int, **override):
    """A correct model reply for the fake policy, quotes taken from page 1."""
    t = fake_policy_truth(seed)
    out = {
        n: {"value": t[n], "page": 1, "quote": f"{label}: {t[n]}"}
        for n, label in {
            "policy_number": "Policy Number",
            "insured_name": "Insured Name",
            "product_name": "Product",
            "policy_start_date": "Policy Start Date",
            "policy_end_date": "Policy End Date",
            "sum_insured": "Sum Insured",
        }.items()
    }
    out.update(override)
    return out


@pytest.mark.parametrize("seed", range(6))
def test_fake_pdf_round_trips(seed):
    doc = _doc(seed)
    assert len(doc.pages) == 1 + seed % 3
    text = normalize(" ".join(p.text for p in doc.pages))
    for value in fake_policy_truth(seed).values():
        assert value in text
    assert set(fake_policy_truth(seed)) == set(FIELD_NAMES)


def test_date_styles_vary_across_seeds():
    starts = {fake_policy_truth(s)["policy_start_date"][2:3] for s in range(12)}
    assert len(starts) > 1


def test_blank_pdf_raises_no_text_layer():
    w = PdfWriter()
    w.add_blank_page(200, 200)
    w.add_blank_page(200, 200)
    buf = BytesIO()
    w.write(buf)
    with pytest.raises(NoTextLayer):
        extract_text(buf.getvalue(), PDF)


def test_image_and_garbage():
    with pytest.raises(NoTextLayer):
        extract_text(b"\x89PNG", "image/png")
    with pytest.raises(UnreadableDocument):
        extract_text(b"not a pdf", PDF)


def test_segmenter_covers_text_and_ids():
    doc = _doc(2)
    clauses = segment_clauses(doc)
    for page in doc.pages:
        mine = [c for c in clauses if c.page == page.number]
        assert [c.id for c in mine] == [f"p{page.number}.c{i}" for i in range(1, len(mine) + 1)]
        assert "\n".join(c.text for c in mine) == page.text
    headings = [c.heading for c in clauses]
    assert "1. Definitions" in headings
    assert "SECTION 4 EXCLUSIONS" in headings
    assert "5. Claims Procedure" in headings


async def test_correct_reply_is_kept():
    gw = FakeGateway([_reply(1)])
    res = await extract_fields(_doc(1), gw)
    truth = fake_policy_truth(1)
    assert [r.name for r in res] == list(FIELD_NAMES)
    assert {r.name: r.value for r in res} == truth
    assert all(r.page == 1 and r.quote for r in res)
    assert len(gw.calls) == 1 and gw.calls[0].task is Task.EXTRACT
    assert gw.calls[0].json_schema is not None


async def test_quote_match_is_case_and_whitespace_insensitive():
    t = fake_policy_truth(1)
    reply = _reply(
        1,
        policy_number={
            "value": t["policy_number"].lower(),
            "page": 1,
            "quote": f"policy   NUMBER:\n{t['policy_number']}",
        },
    )
    res = await extract_fields(_doc(1), FakeGateway([reply]))
    assert res[0].value == t["policy_number"].lower()


async def test_hallucinated_value_becomes_none():
    bad = {"value": "FAKE-9999", "page": 1, "quote": "Policy Number: FAKE-9999"}
    res = await extract_fields(_doc(1), FakeGateway([_reply(1, policy_number=bad)]))
    assert (res[0].value, res[0].page, res[0].quote) == (None, None, None)
    assert res[1].value is not None  # other fields survive


async def test_quote_on_wrong_page_becomes_none():
    t = fake_policy_truth(1)
    bad = {"value": t["policy_number"], "page": 2, "quote": f"Policy Number: {t['policy_number']}"}
    res = await extract_fields(_doc(1), FakeGateway([_reply(1, policy_number=bad)]))
    assert res[0].value is None
    nonexistent = dict(bad, page=7)
    res = await extract_fields(_doc(1), FakeGateway([_reply(1, policy_number=nonexistent)]))
    assert res[0].value is None


async def test_value_not_inside_quote_becomes_none():
    t = fake_policy_truth(1)
    bad = {"value": "FAKE-0002", "page": 1, "quote": f"Policy Number: {t['policy_number']}"}
    res = await extract_fields(_doc(1), FakeGateway([_reply(1, policy_number=bad)]))
    assert res[0].value is None


async def test_null_and_malformed_entries_become_none():
    reply = _reply(
        1,
        policy_number={"value": None, "page": None, "quote": None},
        insured_name="Test Person",
        product_name={"value": "x", "page": "1", "quote": "x"},
    )
    res = await extract_fields(_doc(1), FakeGateway([reply]))
    assert [r.value for r in res[:3]] == [None, None, None]


async def test_dates_are_not_converted():
    res = await extract_fields(_doc(3), FakeGateway([_reply(3)]))
    truth = fake_policy_truth(3)
    assert res[3].value == truth["policy_start_date"]
    assert res[4].value == truth["policy_end_date"]


async def test_invalid_json_gives_all_none():
    res = await extract_fields(_doc(1), FakeGateway(["not json {"]))
    assert [r.name for r in res] == list(FIELD_NAMES)
    assert all((r.value, r.page, r.quote) == (None, None, None) for r in res)


async def test_gateway_error_gives_all_none():
    res = await extract_fields(_doc(1), FakeGateway([GatewayError("boom")]))
    assert all(r.value is None for r in res)
    res = await extract_fields(_doc(1), FakeGateway([RuntimeError("weird")]))
    assert all(r.value is None for r in res)


async def test_unknown_field_is_ignored():
    reply = _reply(1)
    reply["blood_group"] = {"value": "O+", "page": 1, "quote": "O+"}
    res = await extract_fields(_doc(1), FakeGateway([reply]))
    assert [r.name for r in res] == list(FIELD_NAMES)
    assert all(r.value is not None for r in res)


async def test_prompt_text_is_capped():
    gw = FakeGateway([_reply(2)])
    await extract_fields(_doc(2), gw, max_chars=300)
    user = gw.calls[0].messages[1].content
    assert "Policy Number" in user
    assert len(user) < 1200


async def test_no_document_text_in_logs(caplog):
    caplog.set_level("DEBUG")
    await extract_fields(_doc(1), FakeGateway([_reply(1)]))
    t = fake_policy_truth(1)
    assert t["policy_number"] not in caplog.text
    assert t["insured_name"] not in caplog.text


def test_plausible_rejects_prose_and_examples():
    from guidance_ingestion.fields import _plausible

    assert _plausible("policy_number", "FAKE-1234", "Policy Number: FAKE-1234")
    assert _plausible("policy_start_date", "1 April 2031", "Inception: 1 April 2031")
    assert _plausible("product_name", "Sample Care Cover", "Plan: Sample Care Cover")
    # a date or number with no digit is prose, not a value
    assert not _plausible("policy_end_date", "one year later", "ends one year later")
    assert not _plausible("sum_insured", "the schedule of benefits", "shown in the schedule")
    # placeholders and page-marked illustrations
    assert not _plausible("policy_number", "XXXX-0000", "Policy Number: XXXX-0000")
    assert not _plausible("policy_number", "AB-1234", "Example format only: AB-1234")


async def test_implausible_value_with_valid_quote_becomes_none():
    # The quote is on the page, but the value is not a date: must not be kept.
    doc = _doc(1)
    page_line = "Policy Number"
    bad = {"value": "Policy", "page": 1, "quote": page_line}
    res = await extract_fields(doc, FakeGateway([_reply(1, policy_end_date=bad)]))
    assert res[4].name == "policy_end_date" and res[4].value is None
