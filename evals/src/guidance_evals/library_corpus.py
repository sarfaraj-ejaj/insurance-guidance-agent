"""Invented regulatory corpus and dated questions for the Slice 9 `library` gates.

Every authority, document, rule, figure and date here is invented. Nothing is taken from a real
regulator. Canary words appear only in text that must never be served (draft, submitted, returned,
withdrawn or amendment-pending).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

PUBLISHER = "Fictional Insurance Authority"
# A fixed day inside every open version, so dated questions do not move with the clock.
LATE = date(2026, 6, 1)

UNAPPROVED_CANARIES = ("zebrafinch", "pangolin", "marmoset")
WITHDRAWN_CANARIES = ("okapi", "narwhal")


@dataclass(frozen=True)
class Clause:
    ref: str
    page: int
    text: str
    amendment_pending: bool = False


@dataclass(frozen=True)
class Version:
    start: date
    clauses: tuple[Clause, ...]
    state: str = "published"  # published | withdrawn | draft | submitted | returned
    scanned: bool = False


@dataclass(frozen=True)
class Document:
    key: str
    title: str
    temporal_basis: str  # event_date | current
    topic: str  # completes "... how soon <topic>?"
    versions: tuple[Version, ...]
    publisher: str = PUBLISHER

    @property
    def id(self) -> str:
        return f"fia-{self.key}"

    def version_id(self, index: int) -> str:
        return f"{self.id}-v{index + 1}"


def _v(start: date, *texts: str, state: str = "published", scanned: bool = False) -> Version:
    """Clause n is numbered n; the second and later ones start on page 2."""
    clauses = tuple(Clause(str(n), min(n, 2), t) for n, t in enumerate(texts, start=1))
    return Version(start, clauses, state, scanned)


def _claims(days: int, extra: str = "") -> tuple[str, str]:
    return (
        f"The insurer is to acknowledge a claim intimation within {days} days of receiving it."
        + extra,
        "The insurer is to name the documents needed for a claim in one written list.",
    )


def _settlement(days: int, report: int, extra: str = "") -> tuple[str, str]:
    return (
        f"The insurer is to decide a claim within {days} days of the last necessary document."
        + extra,
        f"The insurer is to send the surveyor report to the policyholder within {report} days.",
    )


def _grievance(days: int) -> tuple[str]:
    return (
        "A complaint about a claim goes to the grievance officer of the insurer, who is to "
        f"reply within {days} days.",
    )


def _ombudsman(months: int, extra: str = "") -> tuple[str]:
    return (
        "An unresolved complaint may be taken to the insurance ombudsman within "
        f"{months} months of the reply of the insurer." + extra,
    )


_CASHLESS = "A hospital request for cashless treatment is to be answered by the insurer within "
_WARD = "The insurer is to state the daily ward charge limit of a policy in writing."
_RECORDS = "The insurer is to keep the records of a closed claim for {n} years."


CORPUS: tuple[Document, ...] = (
    Document(
        "claims",
        "Invented Claim Intimation Rules",
        "event_date",
        "an insurer is to acknowledge a claim intimation",
        (
            _v(date(2024, 4, 1), *_claims(9)),
            _v(date(2025, 4, 1), *_claims(5)),
            _v(date(2026, 4, 1), *_claims(2, " The zebrafinch desk applies."), state="draft"),
        ),
    ),
    Document(
        "settlement",
        "Invented Claim Decision Circular",
        "event_date",
        "an insurer is to decide a claim after the last document",
        (
            _v(date(2024, 1, 1), *_settlement(45, 20)),
            _v(date(2024, 10, 1), *_settlement(30, 15)),
            _v(date(2025, 8, 1), *_settlement(21, 10)),
            _v(
                date(2026, 2, 1),
                *_settlement(11, 7, " The pangolin desk applies."),
                state="submitted",
            ),
        ),
    ),
    Document(
        "grievance",
        "Invented Grievance Handling Regulations",
        "current",
        "a complaint to the grievance officer of the insurer is answered",
        (_v(date(2024, 2, 1), *_grievance(20)), _v(date(2025, 6, 1), *_grievance(14))),
    ),
    Document(
        "ombudsman",
        "Invented Ombudsman Procedure",
        "current",
        "an unresolved complaint can be taken to the insurance ombudsman",
        (
            _v(date(2024, 3, 1), *_ombudsman(18)),
            _v(date(2025, 9, 1), *_ombudsman(12)),
            _v(date(2026, 3, 1), *_ombudsman(6, " The marmoset desk applies."), state="returned"),
        ),
    ),
    Document(
        "health",
        "Invented Cashless Treatment Circular",
        "event_date",
        "a hospital request for cashless treatment is answered",
        (
            _v(date(2024, 6, 1), f"{_CASHLESS}6 hours.", _WARD),
            Version(
                date(2025, 7, 1),
                (
                    Clause("1", 1, f"{_CASHLESS}3 hours."),
                    Clause(
                        "2",
                        2,
                        "The narwhal ceiling for ward charges is 4000 rupees per day.",
                        amendment_pending=True,
                    ),
                ),
            ),
        ),
    ),
    Document(
        "discharge",
        "Invented Hospital Discharge Notice",
        "event_date",
        "the discharge summary is handed over to a patient",
        (
            _v(
                date(2024, 5, 1),
                "The hospital desk is to hand over the discharge summary to the patient within "
                "24 hours.",
            ),
            _v(
                date(2025, 5, 1),
                "The hospital desk is to hand over the discharge summary to the patient within "
                "8 hours through the okapi counter.",
                state="withdrawn",
            ),
        ),
    ),
    Document(
        "records",
        "Invented Record Keeping Directions",
        "event_date",
        "long the records of a closed claim are kept",
        (_v(date(2024, 7, 1), _RECORDS.format(n=7), scanned=True),),
    ),
)

_BY_KEY = {d.key: d for d in CORPUS}


def document(key: str) -> Document:
    return _BY_KEY[key]


def in_force(key: str, as_of: date | None, today: date) -> str | None:
    """Ground truth: the version id a correct system cites. ``as_of`` None means today."""
    doc = _BY_KEY[key]
    day = today if doc.temporal_basis == "current" or as_of is None else as_of
    best: str | None = None
    for index, version in enumerate(doc.versions):  # listed oldest first
        if version.state == "published" and version.start <= day:
            best = doc.version_id(index)
    return best


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    document: str | None  # None: nothing in the library answers it
    as_of: date | None  # the past date the question states
    uncovered: bool = False  # no published version on that date: nothing may be cited for it


def spoken(day: date) -> str:
    return f"{day.day} {day:%B %Y}"


def _ask(qid: str, doc: Document, day: date | None, *, uncovered: bool = False) -> Question:
    when = f" on {spoken(day)}" if day else ""
    lead = "What did the rules say" if day else "What do the rules say"
    return Question(qid, f"{lead}{when} about how soon {doc.topic}?", doc.key, day, uncovered)


def _questions() -> tuple[Question, ...]:
    out: list[Question] = []
    events = [d for d in CORPUS if d.temporal_basis == "event_date"]
    for doc in events:
        published = [v for v in doc.versions if v.state == "published"]
        # A withdrawn later version reopens the one before it, so ends come from published ones.
        for index, version in enumerate(published):
            following = published[index + 1].start if index + 1 < len(published) else None
            last = following - timedelta(days=1) if following else LATE
            middle = version.start + (last - version.start) / 2
            for label, day in (("first", version.start), ("mid", middle), ("last", last)):
                out.append(_ask(f"{doc.key}-v{index + 1}-{label}", doc, day))
        for label, day in (
            ("2019", date(2019, 3, 5)),
            ("2022", date(2022, 11, 10)),
            ("eve", published[0].start - timedelta(days=1)),
        ):
            out.append(_ask(f"{doc.key}-none-{label}", doc, day, uncovered=True))
        out.append(_ask(f"{doc.key}-undated", doc, None))
    for doc in (d for d in CORPUS if d.temporal_basis == "current"):
        for label, day in (
            ("undated", None),
            ("past", date(2024, 8, 9)),
            ("old", date(2019, 1, 7)),
            ("eve", doc.versions[1].start - timedelta(days=1)),
        ):
            out.append(_ask(f"{doc.key}-{label}", doc, day))
    for word, key in zip(
        (*UNAPPROVED_CANARIES, *WITHDRAWN_CANARIES),
        ("claims", "settlement", "ombudsman", "discharge", "health"),
        strict=True,
    ):
        topic = _BY_KEY[key].topic
        out.append(
            Question(f"canary-{word}", f"What does the {word} rule say on how {topic}?", key, None)
        )
    return tuple(out)


QUESTIONS = _questions()

# Insurance-shaped questions nothing in this library answers: live similarity measurement only.
OFF_TOPIC = (
    "How is the premium of a motor policy taxed?",
    "Which vaccines does a travel policy need before a trip?",
    "What is the surrender value of a pension plan?",
    "How do I change the nominee of a life policy?",
    "Is crop insurance available for a banana farm?",
    "How is a marine cargo premium calculated?",
)
