"""Semantic cache for PUBLIC answers.

- Scope: PUBLIC only, keyed by (course, assignment).
- Numeric guard: the numbers in the query must match exactly ("x = 3" vs "x = -3").
- Admission: only tool-verified, judge-verified or teacher-approved answers.
- Upkeep: time to live, hit counter (most-hit entries audited first), teacher invalidation.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from typing import Callable

import os

import httpx

from .types import DataClass

ADMIT_SOURCES = {"tool", "judge", "teacher"}
_NUMS = re.compile(r"-?\d+(?:\.\d+)?")


def ollama_embed(text: str, model: str = "nomic-embed-text", url: str | None = None) -> list[float]:
    url = url or os.environ.get("FOCAL_OLLAMA", "http://localhost:11434").rstrip("/")
    r = httpx.post(f"{url}/api/embed", json={"model": model, "input": text}, timeout=60)
    r.raise_for_status()
    return r.json()["embeddings"][0]


def _cos(a: list[float], b: list[float]) -> float:
    na = math.sqrt(sum(x * x for x in a)); nb = math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


@dataclass
class Entry:
    id: int
    query: str
    answer: str
    vec: list[float]
    nums: tuple[str, ...]
    scope: tuple[str, str]
    source: str
    expires: float
    hits: int = 0
    valid: bool = True


@dataclass
class SemanticCache:
    embed: Callable[[str], list[float]] = ollama_embed
    threshold: float = 0.92
    ttl_s: float = 120 * 24 * 3600          # about one term
    entries: list[Entry] = field(default_factory=list)
    rejected: int = 0

    @staticmethod
    def _nums(text: str) -> tuple[str, ...]:
        return tuple(sorted(_NUMS.findall(text)))

    def get(self, query: str, course: str, assignment: str = "", now: float | None = None) -> Entry | None:
        now = time.time() if now is None else now
        live = [e for e in self.entries if e.valid and e.expires > now and e.scope == (course, assignment)]
        if not live:
            return None
        v, nums = self.embed(query), self._nums(query)
        best, best_s = None, -1.0
        for e in live:
            if e.nums != nums:
                continue
            s = _cos(v, e.vec)
            if s > best_s:
                best, best_s = e, s
        if best is not None and best_s >= self.threshold:
            best.hits += 1
            return best
        return None

    def put(self, query: str, answer: str, data_class: DataClass, source: str, course: str,
            assignment: str = "", now: float | None = None) -> bool:
        if data_class != DataClass.PUBLIC or source not in ADMIT_SOURCES:
            self.rejected += 1
            return False
        now = time.time() if now is None else now
        self.entries.append(Entry(len(self.entries), query, answer, self.embed(query), self._nums(query),
                                  (course, assignment), source, now + self.ttl_s))
        return True

    def invalidate(self, entry_id: int) -> None:
        self.entries[entry_id].valid = False

    def audit_queue(self, k: int = 10) -> list[Entry]:
        """Entries to audit first: the most-served ones."""
        return sorted((e for e in self.entries if e.valid), key=lambda e: -e.hits)[:k]
