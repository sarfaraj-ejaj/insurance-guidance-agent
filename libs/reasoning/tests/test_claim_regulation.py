"""Slice 9 escalation items from regulation. The regulator and every rule here are invented."""

import re
from datetime import date
from typing import Any

from guidance_domain import (
    Basis,
    ClaimType,
    ItemCategory,
    Passage,
    SourceType,
    TemporalBasis,
    TextSource,
)
from guidance_reasoning import (
    NEED_EVENT_DATE,
    NO_VERSION_FOR_DATE,
    SOURCE_WITHDRAWN,
    RegulationHit,
    regulation_items,
    render,
)
from guidance_reasoning import claim_wording as w

TODAY = date(2026, 12, 26)
EVENT = date(2025, 3, 3)
QUOTE = "An insurer is to answer a grievance within 14 days."
OMBUDSMAN = "A policyholder may write to the Fictional Ombudsman."


def _passage(**over: Any) -> Passage:
    base: dict[str, Any] = {
        "id": "fia-griev.v1.4.0",
        "source_id": "fia-griev",
        "title": "Fictional Grievance Rules",
        "text": f"4. Grievances. {QUOTE}\n{OMBUDSMAN}",
        "version": "v1",
        "source_type": SourceType.regulation,
        "page": 3,
        "publisher": "Fictional Insurance Authority",
        "reference_no": "FIA/CIR/1/2024",
        "effective_from": date(2024, 4, 1),
        "clause_ref": "4",
        "source_url": "https://example.test/fia/1",
    }
    return Passage(**(base | over))


def _hit(**over: Any) -> RegulationHit:
    base: dict[str, Any] = {
        "topic_code": "grievance_insurer",
        "passage": _passage(),
        "quote": QUOTE,
        "temporal_basis": TemporalBasis.current,
    }
    return RegulationHit(**(base | over))


def _build(*hits: RegulationHit, event: date | None = None, admission: date | None = None) -> Any:
    return regulation_items(
        ClaimType.reimbursement,
        list(hits),
        event_date=event,
        admission_date=admission,
        today=TODAY,
    )


def test_item_is_cited_versioned_and_computes_nothing() -> None:
    out = _build(_hit())
    (item,) = out.items
    assert out.notices == []
    assert item.item_code == "regulation_grievance_insurer"
    assert item.label_code == "grievance_insurer"
    assert item.category is ItemCategory.escalation
    assert item.basis is Basis.regulation_says
    assert item.due_date is None and item.rule is None and not item.conflict
    cite = item.citation
    assert cite is not None
    assert cite.source_type is SourceType.regulation and cite.document_id is None
    assert (cite.quote, cite.passage_id, cite.version) == (QUOTE, "fia-griev.v1.4.0", "v1")
    assert (cite.clause_ref, cite.page, cite.effective_from) == ("4", 3, date(2024, 4, 1))
    assert cite.publisher == "Fictional Insurance Authority"
    assert cite.reference_no == "FIA/CIR/1/2024"
    assert cite.source_url == "https://example.test/fia/1"


def test_render_states_version_and_never_promises() -> None:
    item = _build(_hit()).items[0]
    r = render(item)
    assert r.label == "Complaint route at your insurer"
    assert r.detail == w.REGULATION_DETAIL
    assert r.version_note == (
        "Publisher: Fictional Insurance Authority. Reference: FIA/CIR/1/2024. "
        "In force from 1 April 2024."
    )
    assert r.quote == QUOTE and r.due_note is None
    assert r.version_note in r.template_strings()
    assert not re.search(r"\d", r.label + r.detail)


def test_unknown_publisher_and_reference_are_left_out() -> None:
    p = _passage(publisher=None, reference_no=None)
    r = render(_build(_hit(passage=p)).items[0])
    assert r.version_note == "In force from 1 April 2024."


def test_event_date_without_dates_is_not_cited() -> None:
    out = _build(_hit(temporal_basis=TemporalBasis.event_date))
    assert out.items == [] and out.notices == [NEED_EVENT_DATE]


def test_old_version_is_labelled() -> None:
    p = _passage(effective_to=date(2025, 6, 1))
    out = _build(_hit(passage=p, temporal_basis=TemporalBasis.event_date), admission=EVENT)
    r = render(out.items[0], as_of=EVENT, today=TODAY)
    assert r.version_note is not None
    assert r.version_note.endswith(
        "This is the version in force on 3 March 2025. It has changed since."
    )


def test_version_outside_the_date_is_dropped() -> None:
    p = _passage(effective_to=date(2025, 3, 3))  # exclusive end
    out = _build(_hit(passage=p, temporal_basis=TemporalBasis.event_date), event=EVENT)
    assert out.items == [] and out.notices == [NO_VERSION_FOR_DATE]


def test_unusable_hits_are_dropped() -> None:
    bad = [
        _hit(quote="An insurer is to answer a grievance within 7 days."),  # not verbatim
        _hit(quote="4. Grievances."[:2]),  # no topic word
        _hit(topic_code="submission_window"),  # not an escalation topic
        _hit(passage=_passage(version=None)),
        _hit(passage=_passage(effective_from=None)),
        _hit(passage=_passage(source_type=SourceType.public_info)),
    ]
    assert _build(*bad).items == []


def test_one_item_per_topic_and_both_routes() -> None:
    out = _build(
        _hit(),
        _hit(passage=_passage(id="fia-griev.v1.4.1")),
        _hit(topic_code="grievance_external", quote=OMBUDSMAN),
    )
    assert [i.item_code for i in out.items] == [
        "regulation_grievance_insurer",
        "regulation_grievance_external",
    ]
    assert out.items[0].citation.passage_id == "fia-griev.v1.4.0"


def test_two_versions_of_one_document_cite_neither() -> None:
    other = _passage(id="fia-griev.v2.4.0", version="v2")
    out = _build(_hit(), _hit(topic_code="grievance_external", passage=other, quote=OMBUDSMAN))
    assert out.items == [] and out.notices == [NO_VERSION_FOR_DATE]


def test_scanned_passage_and_withdrawn_source_are_said() -> None:
    item = _build(_hit(passage=_passage(text_source=TextSource.ocr))).items[0]
    r = render(item, withdrawn=True)
    assert r.detail == w.REGULATION_DETAIL  # never "your scan"
    assert r.version_note is not None
    assert w.REGULATION_SCAN_NOTE in r.version_note
    assert r.version_note.endswith(SOURCE_WITHDRAWN)


def test_new_templates_are_listed_for_the_wording_checks() -> None:
    for text in (
        w.REGULATION_DETAIL,
        w.VERSION_PUBLISHER,
        w.VERSION_REFERENCE,
        w.VERSION_IN_FORCE_FROM,
        w.VERSION_CHANGED,
        w.REGULATION_SCAN_NOTE,
        SOURCE_WITHDRAWN,
        NEED_EVENT_DATE,
        NO_VERSION_FOR_DATE,
        w.UNCLEAR_QUESTION_DATE,
    ):
        assert text in w.ALL_TEMPLATES
