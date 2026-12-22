"""Query response shapes for the answer graph.

Matches the design's POST /rag/query response fields. The HTTP router is a
later step; this module only defines the in-process result.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

RefusalReason = Literal[
    "no_relevant_sources",
    "ungrounded_answer",
    "model_declined",
    "no_provider_available",
]

REFUSAL_REASONS: frozenset[str] = frozenset(
    {
        "no_relevant_sources",
        "ungrounded_answer",
        "model_declined",
        "no_provider_available",
    }
)


@dataclass(frozen=True)
class Citation:
    """One cited passage in an answered query."""

    id: str
    doc_id: str
    source_name: str
    source_version: str
    section_id: str
    section_title: str
    page: str | int | None
    record_id: str
    quote: str
    copyright: str
    licence_class: str
    score: float
    chunk_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "docId": self.doc_id,
            "sourceName": self.source_name,
            "sourceVersion": self.source_version,
            "sectionId": self.section_id,
            "sectionTitle": self.section_title,
            "page": self.page if self.page not in ("", None) else None,
            "recordId": self.record_id,
            "quote": self.quote,
            "copyright": self.copyright,
            "licenceClass": self.licence_class,
            "score": self.score,
        }


@dataclass(frozen=True)
class RetrievalInfo:
    top_k: int
    best_score: float
    threshold: float
    embedder: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "topK": self.top_k,
            "bestScore": self.best_score,
            "threshold": self.threshold,
            "embedder": self.embedder,
        }


@dataclass(frozen=True)
class ProviderInfo:
    name: str
    model: str
    fallback_used: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "model": self.model,
            "fallbackUsed": self.fallback_used,
        }


@dataclass(frozen=True)
class QueryResult:
    """Answer-or-refuse result from the LangGraph answer graph."""

    refused: bool
    refusal_reason: RefusalReason | None
    answer: str | None
    citations: tuple[Citation, ...] = field(default_factory=tuple)
    retrieval: RetrievalInfo | None = None
    provider: ProviderInfo | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "refused": self.refused,
            "refusalReason": self.refusal_reason,
            "answer": self.answer,
            "citations": [citation.to_dict() for citation in self.citations],
            "retrieval": None if self.retrieval is None else self.retrieval.to_dict(),
            "provider": None if self.provider is None else self.provider.to_dict(),
        }


def refused_result(
    reason: RefusalReason,
    *,
    retrieval: RetrievalInfo | None = None,
    provider: ProviderInfo | None = None,
) -> QueryResult:
    """Build a refusal with empty citations and no answer text."""
    if reason not in REFUSAL_REASONS:
        raise ValueError(f"Unknown refusal reason: {reason!r}")
    return QueryResult(
        refused=True,
        refusal_reason=reason,
        answer=None,
        citations=(),
        retrieval=retrieval,
        provider=provider,
    )


def answered_result(
    answer: str,
    citations: list[Citation] | tuple[Citation, ...],
    *,
    retrieval: RetrievalInfo | None = None,
    provider: ProviderInfo | None = None,
) -> QueryResult:
    """Build a successful cited answer."""
    if not citations:
        raise ValueError("An answered result requires at least one citation.")
    return QueryResult(
        refused=False,
        refusal_reason=None,
        answer=answer,
        citations=tuple(citations),
        retrieval=retrieval,
        provider=provider,
    )


@dataclass(frozen=True)
class TechniqueSuggestion:
    """One cited technique recommendation."""

    technique: str
    why_relevant: str
    citations: tuple[Citation, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "technique": self.technique,
            "whyRelevant": self.why_relevant,
            "citations": [citation.to_dict() for citation in self.citations],
        }


@dataclass(frozen=True)
class TechniqueResult:
    """Suggest-or-refuse result for read-only technique lookup."""

    refused: bool
    refusal_reason: RefusalReason | None
    suggestions: tuple[TechniqueSuggestion, ...] = field(default_factory=tuple)
    provider: ProviderInfo | None = None
    retrieval: RetrievalInfo | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "refused": self.refused,
            "refusalReason": self.refusal_reason,
            "suggestions": [item.to_dict() for item in self.suggestions],
            "provider": None if self.provider is None else self.provider.to_dict(),
            "retrieval": None if self.retrieval is None else self.retrieval.to_dict(),
        }


def refused_technique_result(
    reason: RefusalReason,
    *,
    retrieval: RetrievalInfo | None = None,
    provider: ProviderInfo | None = None,
) -> TechniqueResult:
    """Build a technique refusal with an empty suggestion list."""
    if reason not in REFUSAL_REASONS:
        raise ValueError(f"Unknown refusal reason: {reason!r}")
    return TechniqueResult(
        refused=True,
        refusal_reason=reason,
        suggestions=(),
        retrieval=retrieval,
        provider=provider,
    )


def answered_technique_result(
    suggestions: list[TechniqueSuggestion] | tuple[TechniqueSuggestion, ...],
    *,
    retrieval: RetrievalInfo | None = None,
    provider: ProviderInfo | None = None,
) -> TechniqueResult:
    """Build a successful technique suggestion payload."""
    if not suggestions:
        raise ValueError("An answered technique result requires at least one suggestion.")
    for item in suggestions:
        if not item.citations:
            raise ValueError("Each technique suggestion requires at least one citation.")
    return TechniqueResult(
        refused=False,
        refusal_reason=None,
        suggestions=tuple(suggestions),
        retrieval=retrieval,
        provider=provider,
    )


def query_result_from_dict(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalise a harness-friendly dict (already camelCase) for tests."""
    return dict(payload)


def as_plain(result: QueryResult) -> dict[str, Any]:
    """Serialize dataclasses without camelCase (debug only)."""
    return asdict(result)
