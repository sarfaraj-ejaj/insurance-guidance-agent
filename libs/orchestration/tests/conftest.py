import pytest
from guidance_domain import Passage, SourceType
from guidance_retrieval import InMemoryIndex, Retriever

WAIT_TEXT = (
    "A waiting period is a length of time after a policy starts during which certain "
    "claims cannot be made. The exact period and which conditions it covers are set out "
    "in the policy wording."
)
DEDUCT_TEXT = (
    "A deductible is the part of an eligible loss that the policyholder agrees to bear "
    "before the insurer pays anything."
)
WAIT_QUOTE = "a length of time after a policy starts during which certain claims cannot be made"


def passage(pid: str, title: str, text: str) -> Passage:
    return Passage(
        id=pid,
        source_id=pid.split(".")[0],
        title=title,
        text=text,
        source_type=SourceType.public_info,
        version="v1",
    )


@pytest.fixture
def passages() -> list[Passage]:
    return [
        passage("waiting-period.basic.1", "Waiting period", WAIT_TEXT),
        passage("deductible.basic.1", "Deductible", DEDUCT_TEXT),
    ]


@pytest.fixture
def index(passages: list[Passage]) -> InMemoryIndex:
    idx = InMemoryIndex()
    for p in passages:
        idx.add(p)
    return idx


@pytest.fixture
def make_retriever(index: InMemoryIndex):  # noqa: ANN201
    def build(gateway):  # noqa: ANN001, ANN202
        return Retriever(index, gateway)

    return build


def compose_ok(quote: str = WAIT_QUOTE, pid: str = "waiting-period.basic.1") -> dict:
    return {
        "answerable": True,
        "claims": [
            {
                "text": "A waiting period delays when some claims can be made.",
                "passage_id": pid,
                "quote": quote,
            }
        ],
        "next_steps": ["Check your policy wording."],
        "missing": [],
    }
