"""Gate 1: vector similarity threshold and keyword overlap.

Refuse with ``no_relevant_sources`` when the best vector similarity is under
the per-embedder threshold, or when no retrieved chunk shares a meaningful
keyword with the question.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from langchain_core.documents import Document

# Calibrated floors per embedder id. Offline fixture embedders use the
# synthetic keys so gate-1 tests stay deterministic without live models.
EMBEDDER_THRESHOLDS: dict[str, float] = {
    "gemini:models/text-embedding-004": 0.55,
    "ollama:nomic-embed-text": 0.55,
    "fixture:synthetic": 0.45,
    "fixture:counting": 0.45,
}

DEFAULT_VECTOR_THRESHOLD = 0.55

_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "of",
        "to",
        "in",
        "on",
        "for",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "what",
        "which",
        "who",
        "whom",
        "whose",
        "where",
        "when",
        "why",
        "how",
        "does",
        "do",
        "did",
        "can",
        "could",
        "should",
        "would",
        "will",
        "with",
        "from",
        "by",
        "as",
        "at",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "into",
        "about",
        "than",
        "then",
        "also",
        "any",
        "all",
        "not",
        "no",
        "yes",
    }
)


@dataclass(frozen=True)
class GradeResult:
    pass_gate: bool
    best_vector_score: float
    threshold: float
    keyword_overlap: bool
    detail: str = ""


def threshold_for_embedder(embedder_id: str) -> float:
    """Return the calibrated similarity floor for ``embedder_id``."""
    if embedder_id in EMBEDDER_THRESHOLDS:
        return EMBEDDER_THRESHOLDS[embedder_id]
    # Prefix match for versioned model ids.
    for key, value in EMBEDDER_THRESHOLDS.items():
        if embedder_id.startswith(key) or key.startswith(embedder_id):
            return value
    return DEFAULT_VECTOR_THRESHOLD


def meaningful_keywords(text: str) -> set[str]:
    """Tokens of length >= 3 after stopword removal."""
    tokens = {token.lower() for token in _TOKEN_RE.findall(text or "")}
    return {token for token in tokens if len(token) >= 3 and token not in _STOPWORDS}


def has_keyword_overlap(question: str, documents: Sequence[Document]) -> bool:
    """True when at least one chunk shares a meaningful keyword with the question."""
    question_keys = meaningful_keywords(question)
    if not question_keys:
        return False
    for document in documents:
        chunk_keys = meaningful_keywords(document.page_content)
        if question_keys & chunk_keys:
            return True
    return False


def best_vector_score(documents: Sequence[Document]) -> float:
    """Highest vector similarity among retrieved documents."""
    best = 0.0
    for document in documents:
        raw = document.metadata.get("vector_score")
        if raw is None:
            raw = document.metadata.get("score", 0.0)
        try:
            score = float(raw)
        except (TypeError, ValueError):
            score = 0.0
        if score > best:
            best = score
    return best


def grade_retrieval(
    question: str,
    documents: Sequence[Document],
    *,
    embedder_id: str,
    threshold: float | None = None,
) -> GradeResult:
    """Apply gate 1: similarity threshold AND keyword overlap."""
    floor = threshold_for_embedder(embedder_id) if threshold is None else threshold
    if not documents:
        return GradeResult(
            pass_gate=False,
            best_vector_score=0.0,
            threshold=floor,
            keyword_overlap=False,
            detail="No documents retrieved.",
        )
    score = best_vector_score(documents)
    overlap = has_keyword_overlap(question, documents)
    if score < floor:
        return GradeResult(
            pass_gate=False,
            best_vector_score=score,
            threshold=floor,
            keyword_overlap=overlap,
            detail=f"Best vector score {score:.4f} is under threshold {floor:.4f}.",
        )
    if not overlap:
        return GradeResult(
            pass_gate=False,
            best_vector_score=score,
            threshold=floor,
            keyword_overlap=False,
            detail="No meaningful keyword overlap between question and chunks.",
        )
    return GradeResult(
        pass_gate=True,
        best_vector_score=score,
        threshold=floor,
        keyword_overlap=True,
    )
