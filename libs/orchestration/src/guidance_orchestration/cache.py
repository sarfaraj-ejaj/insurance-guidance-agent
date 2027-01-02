"""In-memory caches for repeatable work (Slice 7, D8). Process memory only, never persisted.

Keys are SHA-256 digests of their parts, so no user id, question or document hash is kept as
readable text, and nothing here is ever logged. Whatever makes a result user-specific (the user id,
the document content hashes) is part of the key: another user, or a changed document, misses.

There is deliberately no cache of ANALYSE answers: they depend on passage wording that differs per
user.
"""

import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from guidance_reasoning import Candidate


def cache_key(*parts: object) -> str:
    """Digest of the parts. Parts are separated so ``("a", "bc")`` and ``("ab", "c")`` differ."""
    h = hashlib.sha256()
    for part in parts:
        h.update(str(part).encode())
        h.update(b"\x1f")
    return h.hexdigest()


def schema_digest(schema: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()


class TtlLru:
    """Bounded least-recently-used cache with an expiry. Not thread-safe (one event loop)."""

    def __init__(
        self,
        max_entries: int = 256,
        ttl_s: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max = max_entries
        self._ttl = ttl_s
        self._clock = clock
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Any | None:
        item = self._data.get(key)
        if item is None or self._clock() - item[0] > self._ttl:
            self._data.pop(key, None)
            self.misses += 1
            return None
        self._data.move_to_end(key)
        self.hits += 1
        return item[1]

    def put(self, key: str, value: Any) -> None:
        self._data[key] = (self._clock(), value)
        self._data.move_to_end(key)
        while len(self._data) > self._max:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


class ChatCache:
    """Merged classify+rewrite results, keyed by the MASKED question and the prompt version.

    The output depends only on that text, so the key holds no user id. The value is the intent
    label and the rewritten query: no document text ever goes in.
    """

    def __init__(self, store: TtlLru | None = None) -> None:
        self._store = store or TtlLru(256, 3600.0)

    @staticmethod
    def key(prompt_version_id: str, masked_question: str) -> str:
        return cache_key("classify_rewrite", prompt_version_id, masked_question)

    def get(self, key: str) -> tuple[str, str] | None:
        value = self._store.get(key)
        return value if isinstance(value, tuple) else None

    def put(self, key: str, intent: str, query: str) -> None:
        self._store.put(key, (intent, query))


class CandidateCache:
    """Claim extraction candidates per (user, documents + content hashes, group, prompt, schema).

    Candidates are verified again against the retrieved passages on every build, so a stale entry
    cannot create an unsupported quote. A document that changes changes its hash, so it misses.
    """

    def __init__(self, store: TtlLru | None = None) -> None:
        self._store = store or TtlLru(128, 3600.0)

    @staticmethod
    def key(
        user_id: str,
        document_hashes: dict[str, str],
        group: str,
        prompt_version_id: str,
        schema: dict[str, Any],
    ) -> str:
        docs = ",".join(f"{d}:{h}" for d, h in sorted(document_hashes.items()))
        return cache_key(
            "claim_candidates", user_id, docs, group, prompt_version_id, schema_digest(schema)
        )

    def get(self, key: str) -> list[Candidate] | None:
        value = self._store.get(key)
        return list(value) if isinstance(value, list) else None

    def put(self, key: str, candidates: list[Candidate]) -> None:
        self._store.put(key, list(candidates))


TermRef = tuple[str, str, str, int, int]  # kind, category, passage id, start, end


class TermCache:
    """Verified expense terms per (user, documents + content hashes, prompt, schema).

    Holds no quote and nothing about a bill: only where in a passage each term stands. The quote is
    cut from the stored passage again and verified again on every hit.
    """

    def __init__(self, store: TtlLru | None = None) -> None:
        self._store = store or TtlLru(128, 3600.0)

    @staticmethod
    def key(
        user_id: str,
        document_hashes: dict[str, str],
        prompt_version_id: str,
        schema: dict[str, Any],
    ) -> str:
        docs = ",".join(f"{d}:{h}" for d, h in sorted(document_hashes.items()))
        return cache_key("expense_terms", user_id, docs, prompt_version_id, schema_digest(schema))

    def get(self, key: str) -> list[TermRef] | None:
        value = self._store.get(key)
        return list(value) if isinstance(value, list) else None

    def put(self, key: str, refs: list[TermRef]) -> None:
        self._store.put(key, list(refs))


class EmbeddingCache:
    """Query embeddings by query text and model label. Process memory only."""

    def __init__(self, store: TtlLru | None = None) -> None:
        self._store = store or TtlLru(512, 3600.0)

    def get(self, query: str) -> list[float] | None:
        value = self._store.get(cache_key("embed", query))
        return list(value) if isinstance(value, list) else None

    def put(self, query: str, embedding: list[float]) -> None:
        self._store.put(cache_key("embed", query), list(embedding))


_chat = ChatCache()
_candidates = CandidateCache()
_embeddings = EmbeddingCache()
_terms = TermCache()


def process_term_cache() -> TermCache:
    """The shared per-process cache; pass it in ``ExpenseDeps.cache`` to turn caching on."""
    return _terms


def process_chat_cache() -> ChatCache:
    """The shared per-process cache; pass it in ``PrivateDeps.cache`` to turn caching on."""
    return _chat


def process_candidate_cache() -> CandidateCache:
    """The shared per-process cache; pass it in ``ClaimDeps.cache`` to turn caching on."""
    return _candidates


def process_embedding_cache() -> EmbeddingCache:
    """The shared per-process cache; pass it to ``PgPrivateRetriever(embedding_cache=...)``."""
    return _embeddings
