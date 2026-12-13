"""In-memory index for tests: BM25-style token overlap and cosine similarity."""

import math
import re
from collections import Counter

from guidance_domain import Passage

from guidance_retrieval.types import Filters, Hit

_TOKEN = re.compile(r"\w+")
_K1 = 1.5
_B = 0.75


def tokenize(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


class InMemoryIndex:
    def __init__(self) -> None:
        self._items: list[tuple[Passage, list[str], list[float] | None]] = []

    def add(self, passage: Passage, embedding: list[float] | None = None) -> None:
        tokens = tokenize(f"{passage.title} {passage.text}")
        self._items.append((passage, tokens, embedding))

    async def fulltext(self, query: str, filters: Filters, limit: int) -> list[Hit]:
        q_terms = set(tokenize(query))
        pool = [(p, t) for p, t, _ in self._items if filters.matches(p)]
        if not q_terms or not pool:
            return []
        n = len(self._items)
        df = {term: sum(1 for _, t, _ in self._items if term in t) for term in q_terms}
        avg_len = sum(len(t) for _, t in pool) / len(pool) or 1.0
        hits: list[Hit] = []
        for p, tokens in pool:
            tf = Counter(tokens)
            score = 0.0
            for term in q_terms:
                f = tf.get(term, 0)
                if not f:
                    continue
                idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
                score += idf * f * (_K1 + 1) / (f + _K1 * (1 - _B + _B * len(tokens) / avg_len))
            if score > 0:
                hits.append(Hit(p, score))
        return _top(hits, limit)

    async def vector(self, embedding: list[float], filters: Filters, limit: int) -> list[Hit]:
        hits: list[Hit] = []
        for p, _, emb in self._items:
            if emb is None or not filters.matches(p):
                continue
            sim = _cosine(embedding, emb)
            if sim is not None:
                hits.append(Hit(p, sim))
        return _top(hits, limit)


def _top(hits: list[Hit], limit: int) -> list[Hit]:
    return sorted(hits, key=lambda h: (-h.rank_score, h.passage.id))[:limit]


def _cosine(a: list[float], b: list[float]) -> float | None:
    if len(a) != len(b):
        return None
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return None
    return sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)
