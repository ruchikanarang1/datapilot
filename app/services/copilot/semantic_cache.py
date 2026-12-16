from __future__ import annotations

import math
import re
import time
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {"what", "is", "are", "the", "a", "an", "show", "me", "give", "tell", "please", "can", "you"}
)


def _vectorize(text: str) -> Counter[str]:
    """Build a lightweight word + bigram frequency vector (stopwords stripped) for <2ms semantic matching."""
    words = [w for w in _TOKEN_RE.findall(text.lower()) if w not in _STOPWORDS]
    if not words:
        words = _TOKEN_RE.findall(text.lower())
    vec: Counter[str] = Counter(words)
    for i in range(len(words) - 1):
        vec[f"{words[i]}_{words[i + 1]}"] += 1
    return vec


def _cosine_similarity(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = set(a.keys()) & set(b.keys())
    dot = sum(a[k] * b[k] for k in common)
    if dot == 0:
        return 0.0
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    return dot / (norm_a * norm_b)


@dataclass
class CacheEntry:
    scope: str
    normalized_text: str
    vector: Counter[str]
    payload: Any
    expires_at: float


class SemanticCache:
    """Two-tier (L1 Exact + L2 Cosine-Similarity) TTL cache scoped per schema/dashboard."""

    def __init__(
        self,
        *,
        similarity_threshold: float = 0.85,
        ttl_seconds: float = 300.0,
        max_entries: int = 500,
    ) -> None:
        self.similarity_threshold = similarity_threshold
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._exact: dict[str, CacheEntry] = {}

    @staticmethod
    def _normalize(text: str) -> str:
        return " ".join(_TOKEN_RE.findall(text.lower()))

    @staticmethod
    def _exact_key(scope: str, norm_text: str) -> str:
        return sha256(f"{scope}|{norm_text}".encode("utf-8")).hexdigest()

    def _evict_expired(self, now: float) -> None:
        expired = [k for k, v in self._exact.items() if v.expires_at <= now]
        for k in expired:
            self._exact.pop(k, None)

    def get(self, scope: str, query: str) -> tuple[Any | None, str]:
        """Return (cached_payload, hit_type) where hit_type is 'exact', 'semantic', or 'none'."""
        now = time.monotonic()
        self._evict_expired(now)

        norm = self._normalize(query)
        key = self._exact_key(scope, norm)
        if key in self._exact:
            return self._exact[key].payload, "exact"

        q_vec = _vectorize(query)
        best_score = 0.0
        best_payload: Any = None
        for entry in self._exact.values():
            if entry.scope != scope:
                continue
            score = _cosine_similarity(q_vec, entry.vector)
            if score > best_score:
                best_score = score
                best_payload = entry.payload

        if best_score >= self.similarity_threshold:
            return best_payload, "semantic"

        return None, "none"

    def set(self, scope: str, query: str, payload: Any) -> None:
        now = time.monotonic()
        self._evict_expired(now)
        if len(self._exact) >= self.max_entries:
            oldest_key = next(iter(self._exact))
            self._exact.pop(oldest_key, None)

        norm = self._normalize(query)
        key = self._exact_key(scope, norm)
        self._exact[key] = CacheEntry(
            scope=scope,
            normalized_text=norm,
            vector=_vectorize(query),
            payload=payload,
            expires_at=now + self.ttl_seconds,
        )

    def invalidate_scope(self, scope: str) -> None:
        to_remove = [k for k, v in self._exact.items() if v.scope == scope]
        for k in to_remove:
            self._exact.pop(k, None)


semantic_cache = SemanticCache()
