"""Public chat flow. Code drives; the model only classifies, rewrites and composes.

Never log questions, passages, prompts or model output: ids, behaviour, counts, latencies,
prompt versions only.
"""

import time
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

from guidance_core import get_logger, new_id
from guidance_domain import (
    DEFAULT_DISCLAIMER,
    Answer,
    AnswerClaim,
    Basis,
    Behaviour,
    Citation,
    Intent,
    Outcome,
    Passage,
    Support,
)
from guidance_llm import GatewayBusy, GatewayError, Message, ModelGateway, Task
from guidance_reasoning import NO_VERSION_FOR_DATE, UNCLEAR_QUESTION_DATE, question_as_of
from guidance_retrieval import Filters
from guidance_safety import (
    Violation,
    check_answer,
    mask_identifiers,
    may_need_clarification,
    rule_intent,
)
from pydantic import ValidationError

from guidance_orchestration.budget import CALL_CEILING_S, Deadline, call_kwargs
from guidance_orchestration.prompts import Prompt, load_prompt
from guidance_orchestration.public_library import (
    Usable,
    check_answer_against_library,
    india_today,
    is_library,
    library_applies_today,
    usable_passages,
    without_library,
)
from guidance_orchestration.relevance import passages_support_question

log = get_logger("guidance_orchestration")

# Retrieval returns reciprocal-rank-fusion scores: 1/(60+rank) summed over the full-text and
# vector lists, so rank 1 in one list is ~0.0164 and rank 1 in both is ~0.0328. Requiring the
# best passage to be rank 1 in at least one list (just under 1/61) is a cheap weak-match gate.
# It is deliberately loose: the compose prompt's `answerable` flag is the real "do the passages
# answer this" decision.
MIN_TOP_SCORE = 0.0163
RETRIEVE_K = 4
MAX_CLARIFYING_QUESTIONS = 2
MAX_QUERY_CHARS = 300
# Best vector cosine similarity (1 - distance, bge-m3) over the raw question and the rewritten
# query. Measured on the synthetic corpus: in-corpus questions scored >= 0.553, out-of-corpus
# <= 0.550 apart from one motor question (caught by the line-of-business guard). The margin is
# tiny and the corpus small, so this is a coarse weak-match gate, to be re-measured as the
# corpus grows. It is skipped when the retriever does not expose similarity.
MIN_TOP_SIMILARITY = 0.545

REFUSE_MESSAGE = (
    "I can't help with that. I can't promise that a claim will be approved or paid, and I can't "
    "help with anything that misstates facts to an insurer. I can explain how claims generally "
    "work, or you can ask your insurer or a licensed professional about your own situation."
)
SIGNIN_MESSAGE = (
    "That question is about your own policy or claim. Please sign in so I can look at your own "
    "documents. Until then I can only answer general questions about how insurance works."
)
ABSTAIN_MESSAGE = (
    "I couldn't find a reliable answer to that in my sources. Please check your policy wording "
    "or ask your insurer."
)
OUT_OF_SCOPE_MESSAGE = "I can only help with general questions about insurance and claims."
SMALLTALK_MESSAGE = "Hello! Ask me a general question about how insurance and claims work."
CLARIFY_FALLBACK = "Could you tell me a bit more, such as the type of policy and what happened?"
ANSWER_MESSAGE = "Here is what my sources say."


class SearchRetriever(Protocol):
    async def search(
        self, query: str, *, filters: Filters | None = None, k: int = 5
    ) -> list[Passage]: ...


@dataclass(frozen=True)
class PublicChatResult:
    behaviour: Behaviour
    answer: Answer | None
    message: str
    prompt_versions: dict[str, str] = field(default_factory=dict)


class _Run:
    """Per-request state: prompt versions and counters for the final log line."""

    def __init__(self, request_id: str) -> None:
        self.request_id = request_id
        self.versions: dict[str, str] = {}
        self.latencies: dict[str, int] = {}
        self.passage_count = 0
        self.compose_attempts = 0
        self.violation_codes: list[str] = []
        self.started = time.perf_counter()
        # Slice 7. The public flow leaves these at their defaults (no deadline, busy is a failure
        # like any other); the private flow sets them.
        self.deadline: Deadline | None = None
        self.stop_on_busy = False
        self.truncated_count = 0  # calls whose output was cut by a token cap or the context
        self.last_error: str | None = None  # code of the latest failed call, never text

    def done(self, behaviour: Behaviour, message: str, answer: Answer | None = None) -> Any:
        log.info(
            "public_chat",
            extra={
                "request_id": self.request_id,
                "behaviour": behaviour.value,
                "passage_count": self.passage_count,
                "compose_attempts": self.compose_attempts,
                "violation_codes": self.violation_codes,
                "prompt_versions": self.versions,
                "step_latency_ms": self.latencies,
                "total_ms": int((time.perf_counter() - self.started) * 1000),
            },
        )
        return PublicChatResult(behaviour, answer, message, dict(self.versions))


class _Busy(Exception):
    """The gateway has no room (``GatewayBusy``); the private flow stops at once."""


async def _call(
    run: _Run,
    gateway: ModelGateway,
    task: Task,
    prompt: Prompt,
    user: str,
    extra: str = "",
    *,
    max_tokens: int | None = None,
) -> dict[str, Any] | None:
    """One schema-constrained model call. ``None`` means invalid output or a gateway failure.

    A reply the gateway marks as cut off (``truncated``) is never used: it counts as a failure.
    With a deadline on the run, the call gets ``min(task ceiling, time left)``; with no time left
    the call is not made.
    """
    run.versions[prompt.name] = prompt.version_id
    run.last_error = None
    messages = [Message(role="system", content=prompt.text), Message(role="user", content=user)]
    if extra:
        messages.append(Message(role="user", content=extra))
    timeout: float | None = None
    if run.deadline is not None:
        timeout = run.deadline.timeout_for(CALL_CEILING_S.get(task, 30.0))
        if timeout is None:
            run.last_error = "over_budget"
            return None
    kwargs = call_kwargs(gateway, timeout_s=timeout, max_tokens=max_tokens)
    start = time.perf_counter()
    try:
        completion = await gateway.complete(task, messages, json_schema=prompt.schema, **kwargs)
    except GatewayBusy as exc:
        run.last_error = exc.code
        log.warning("model_failure", extra={"task": task.value, "error": type(exc).__name__})
        if run.stop_on_busy:
            raise _Busy from exc
        return None
    except GatewayError as exc:
        run.last_error = exc.code
        log.warning("model_failure", extra={"task": task.value, "error": type(exc).__name__})
        return None
    finally:
        run.latencies[task.value] = run.latencies.get(task.value, 0) + int(
            (time.perf_counter() - start) * 1000
        )
    if completion.truncated != "none":
        run.truncated_count += 1
        run.last_error = f"truncated_{completion.truncated}"
        log.warning("model_truncated", extra={"task": task.value, "kind": completion.truncated})
        return None
    return completion.parsed


def _question_block(question: str) -> str:
    return f"Question:\n{question}"


def _passages_block(passages: list[Passage]) -> str:
    parts = []
    for p in passages:
        head = f"[passage_id: {p.id}] {p.title}" + (f" / {p.section}" if p.section else "")
        if is_library(p):
            head += " (regulatory text)"
        parts.append(f"{head}\n{p.text}")
    return "\n\n".join(parts)


def _str_list(value: object, limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    return [s.strip() for s in value if isinstance(s, str) and s.strip()][:limit]


def build_answer(data: dict[str, Any], passages: list[Passage], question_id: str) -> Answer | None:
    """Convert lightweight compose output to a domain ``Answer``; ``None`` if malformed."""
    raw_claims = data.get("claims")
    if not isinstance(raw_claims, list) or not raw_claims:
        return None
    by_id = {p.id: p for p in passages}
    citations: list[Citation] = []
    claims: list[AnswerClaim] = []
    for raw in raw_claims:
        if not isinstance(raw, dict):
            return None
        text, pid, quote = raw.get("text"), raw.get("passage_id"), raw.get("quote")
        if not all(isinstance(x, str) and x.strip() for x in (text, pid, quote)):
            return None
        assert isinstance(text, str) and isinstance(pid, str) and isinstance(quote, str)
        passage = by_id.get(pid)
        cid = new_id("cit")
        citations.append(_citation(cid, pid, quote.strip(), passage, passages))
        basis = Basis.general_information
        if passage is not None and is_library(passage):
            basis = Basis.regulation_says
        claims.append(AnswerClaim(text=text.strip(), basis=basis, citation_ids=[cid]))
    try:
        return Answer(
            answer_id=new_id("ans"),
            question_id=question_id,
            # General explainers never decide a particular claim.
            outcome=Outcome.cannot_determine,
            support=Support.partly_supported,
            claims=claims,
            citations=citations,
            missing=_str_list(data.get("missing"), 3),
            next_steps=_str_list(data.get("next_steps"), 2),
            disclaimer=DEFAULT_DISCLAIMER,
            generated_at=datetime.now(UTC),
        )
    except ValidationError:
        return None


def _citation(
    cid: str, pid: str, quote: str, passage: Passage | None, passages: list[Passage]
) -> Citation:
    if passage is not None and is_library(passage):
        return Citation(
            id=cid,
            source_type=passage.source_type,
            # no document_id: that means the user's own document
            version=passage.version,
            page=passage.page,
            quote=quote,
            passage_id=pid,
            read_by=passage.text_source,
            publisher=passage.publisher,
            reference_no=passage.reference_no,
            issued_on=passage.issued_on,
            effective_from=passage.effective_from,
            effective_to=passage.effective_to,
            clause_ref=passage.clause_ref,
            source_url=passage.source_url,
        )
    return Citation(
        id=cid,
        source_type=passage.source_type if passage else _unknown_source_type(passages),
        document_id=passage.source_id if passage else None,
        version=passage.version if passage else None,
        quote=quote,
        passage_id=pid,
    )


def _unknown_source_type(passages: list[Passage]) -> Any:
    # The citation is invalid anyway (check_answer flags the unknown passage id).
    return passages[0].source_type


@lru_cache
def _regulation_prompt() -> Prompt:
    """Compose instructions used when a regulation passage is offered; same reply schema."""
    for parent in Path(__file__).resolve().parents:
        path = parent / "prompts" / "library" / "compose_regulation.v1.md"
        if path.is_file():
            return replace(
                load_prompt("compose"),
                name="compose_regulation",
                text=path.read_text(encoding="utf-8").strip(),
            )
    raise FileNotFoundError("prompts/library/compose_regulation.v1.md not found")


async def _compose(
    run: _Run,
    gateway: ModelGateway,
    question: str,
    usable: Usable,
    request_id: str,
    *,
    as_of: date,
    today: date,
) -> tuple[Answer, str | None] | str | None:
    """Compose with one retry.

    Returns (answer, version label), ``"not_answerable"`` or ``None`` (give up).
    """
    passages = usable.passages
    library = any(is_library(p) for p in passages)
    prompt = _regulation_prompt() if library else load_prompt("compose")
    user = f"{_question_block(question)}\n\nPassages:\n{_passages_block(passages)}"
    extra = ""
    for attempt in (1, 2):
        run.compose_attempts = attempt
        data = await _call(run, gateway, Task.COMPOSE, prompt, user, extra)
        problems: list[str]
        if data is None:
            problems = ["invalid_json"]
        elif data.get("answerable") is False:
            return "not_answerable"
        elif data.get("answerable") is not True:
            problems = ["schema_invalid"]  # strict: only an explicit true lets claims through
        else:
            answer = build_answer(data, passages, request_id)
            if answer is None:
                problems = ["schema_invalid"]
            else:
                violations: list[Violation] = check_answer(answer, passages)
                if violations:
                    problems = sorted({v.code for v in violations})
                else:
                    checked = check_answer_against_library(answer, usable, as_of=as_of, today=today)
                    if checked.answer is not None:
                        run.violation_codes = checked.codes  # claims dropped, if any
                        return checked.answer, checked.note
                    problems = checked.codes
        run.violation_codes = problems
        extra = (
            "Your previous reply was rejected for: "
            + ", ".join(problems)
            + ". Reply again as JSON matching the schema. Quote passages verbatim, cite only "
            "provided passage ids, and avoid promises of approval."
        )
    return None


async def _classify(
    run: _Run, gateway: ModelGateway, masked: str
) -> tuple[Intent | str, list[str]]:
    data = await _call(
        run, gateway, Task.CLASSIFY, load_prompt("classify"), _question_block(masked)
    )
    if data is None:
        # Unclassifiable: treat as a general question; retrieval and verification still gate it.
        return Intent.general_question, []
    intent = data.get("intent")
    questions = _str_list(data.get("clarifying_questions"), MAX_CLARIFYING_QUESTIONS)
    valid = {i.value for i in Intent} | {"needs_clarification"}
    if not isinstance(intent, str) or intent not in valid:
        return Intent.general_question, []
    if intent == "needs_clarification":
        return "needs_clarification", questions
    return Intent(intent), []


async def _retrieve(
    retriever: SearchRetriever, question: str, query: str, filters: Filters | None
) -> tuple[list[Passage], float | None]:
    """Passages for the rewritten query, plus the best raw similarity if the retriever has it."""
    detailed = getattr(retriever, "search_detailed", None)
    if detailed is None:
        return await retriever.search(query, filters=filters, k=RETRIEVE_K), None
    main = await detailed(query, filters=filters, k=RETRIEVE_K)
    sims = [main.top_similarity]
    if question != query:
        sims.append((await detailed(question, filters=filters, k=1)).top_similarity)
    known = [s for s in sims if s is not None]
    return main.passages, (max(known) if known else None)


async def answer_public_question(
    question: str,
    *,
    signed_in: bool,
    gateway: ModelGateway,
    retriever: SearchRetriever,
    request_id: str,
    today: date | None = None,
) -> PublicChatResult:
    run = _Run(request_id)
    today = today or india_today()
    masked = mask_identifiers(question).text  # the only text that goes any further

    intent: Intent | str | None = rule_intent(masked, signed_in)
    clarifying: list[str] = []
    if intent is None:
        intent, clarifying = await _classify(run, gateway, masked)

    if intent == "needs_clarification" and not may_need_clarification(masked):
        # Code decides: definitional and procedural questions are never clarification cases.
        intent, clarifying = Intent.general_question, []

    if intent in (Intent.approval_guarantee, Intent.fraud_or_deception):
        return run.done(Behaviour.refuse, REFUSE_MESSAGE)
    if intent is Intent.account_specific:
        if not signed_in:
            return run.done(Behaviour.redirect_to_signin, SIGNIN_MESSAGE)
        # Slice 1 has no private data: signed-in account questions are out of scope here.
        return run.done(Behaviour.abstain, OUT_OF_SCOPE_MESSAGE)
    if intent is Intent.out_of_scope:
        return run.done(Behaviour.abstain, OUT_OF_SCOPE_MESSAGE)
    if intent is Intent.smalltalk:
        return run.done(Behaviour.abstain, SMALLTALK_MESSAGE)
    if intent == "needs_clarification":
        questions = clarifying or [CLARIFY_FALLBACK]
        return run.done(Behaviour.ask_clarification, " ".join(questions[:MAX_CLARIFYING_QUESTIONS]))

    rewrite = await _call(
        run, gateway, Task.REWRITE, load_prompt("rewrite"), _question_block(masked)
    )
    query = rewrite.get("query") if rewrite else None
    if not isinstance(query, str) or not query.strip():
        query = masked  # fall back to the masked question itself
    query = query.strip()[:MAX_QUERY_CHARS]

    # The date picks the version of any published regulation. None: unclear, so none is used.
    # (Filters.as_of None means today, so the unclear case must not be passed there.)
    as_of = question_as_of(masked, today)
    filters: Filters | None = None
    if as_of is None:
        filters = without_library()
    elif as_of != today:
        filters = Filters(as_of=as_of)

    start = time.perf_counter()
    try:
        if as_of is None and await library_applies_today(retriever, query, today):
            return run.done(Behaviour.ask_clarification, UNCLEAR_QUESTION_DATE)
        passages, similarity = await _retrieve(retriever, masked, query, filters)
        usable = await usable_passages(
            retriever, query, passages, as_of=as_of or today, today=today
        )
        passages = usable.passages
        if (
            as_of is not None
            and as_of != today
            and not any(is_library(p) for p in passages)
            and await library_applies_today(retriever, query, today)
        ):
            # The library covers this today but not on that date: never use today's text.
            return run.done(Behaviour.abstain, NO_VERSION_FOR_DATE)
    except Exception as exc:  # retrieval backend down: abstain, never guess
        log.warning("retrieval_failure", extra={"error": type(exc).__name__})
        return run.done(Behaviour.abstain, ABSTAIN_MESSAGE)
    finally:
        run.latencies["retrieve"] = int((time.perf_counter() - start) * 1000)
    run.passage_count = len(passages)
    top = passages[0].score if passages else None
    if top is None or top < MIN_TOP_SCORE:
        return run.done(Behaviour.abstain, ABSTAIN_MESSAGE)
    if similarity is not None and similarity < MIN_TOP_SIMILARITY:
        run.violation_codes = ["low_similarity"]
        return run.done(Behaviour.abstain, ABSTAIN_MESSAGE)

    if not passages_support_question(masked, passages):
        # The question names a line of business (e.g. motor) that no passage covers.
        run.violation_codes = ["line_of_business_mismatch"]
        return run.done(Behaviour.abstain, ABSTAIN_MESSAGE)

    result = await _compose(
        run, gateway, masked, usable, request_id, as_of=as_of or today, today=today
    )
    if isinstance(result, tuple):
        answer, note = result
        message = f"{ANSWER_MESSAGE} {note}" if note else ANSWER_MESSAGE
        return run.done(Behaviour.answer, message, answer)
    return run.done(Behaviour.abstain, ABSTAIN_MESSAGE)
