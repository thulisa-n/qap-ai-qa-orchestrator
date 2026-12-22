"""Request and response schemas for the ``/rag`` HTTP API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.src.rag.provider_policy import PRIVATE_LICENCE_CLASSES, SYNTHETIC
from app.src.rag.result import RefusalReason

DOC_ID_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,127}$"
DOC_TYPE_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
MAX_DOCUMENT_TEXT_CHARS = 200_000
MAX_SOURCE_NAME_CHARS = 300
MAX_QUESTION_CHARS = 500
MIN_QUESTION_CHARS = 3
SHORT_TEXT_CHARS = 300


class DocumentIngestRequest(BaseModel):
    """Ingest or replace one synthetic text/Markdown document."""

    docId: str = Field(min_length=1, max_length=128, pattern=DOC_ID_PATTERN)
    sourceName: str = Field(min_length=1, max_length=MAX_SOURCE_NAME_CHARS)
    sourceVersion: str = Field(min_length=1, max_length=64)
    sourceDate: str = Field(min_length=1, max_length=32)
    text: str = Field(min_length=1, max_length=MAX_DOCUMENT_TEXT_CHARS)
    licenceClass: str = SYNTHETIC
    docType: str | None = Field(default=None, max_length=64)

    @field_validator("licenceClass")
    @classmethod
    def refuse_private_licence(cls, value: str) -> str:
        cleaned = (value or "").strip() or SYNTHETIC
        if cleaned in PRIVATE_LICENCE_CLASSES:
            raise ValueError(
                "Private licence classes cannot be ingested through this API."
            )
        if cleaned != SYNTHETIC:
            raise ValueError("Only synthetic documents may be ingested through this API.")
        return cleaned

    @field_validator("docType")
    @classmethod
    def validate_doc_type(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        import re

        if not re.fullmatch(DOC_TYPE_PATTERN, cleaned):
            raise ValueError(
                "docType must be 1 to 64 characters of lowercase letters, "
                "digits, hyphen, or underscore."
            )
        return cleaned


class DocumentIngestResponse(BaseModel):
    docId: str
    tenantId: str
    chunkCount: int
    replaced: bool
    sourceName: str
    sourceVersion: str
    licenceClass: str
    docType: str | None = None


class DocumentListResponse(BaseModel):
    tenantId: str
    documents: list[dict[str, Any]]


class SearchRequest(BaseModel):
    query: str = Field(min_length=MIN_QUESTION_CHARS, max_length=MAX_QUESTION_CHARS)
    topK: int = Field(default=5, ge=1, le=10)
    docTypes: list[str] | None = None

    @field_validator("docTypes")
    @classmethod
    def validate_doc_types(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned: list[str] = []
        import re

        for item in value:
            if not isinstance(item, str):
                raise ValueError("docTypes entries must be strings.")
            piece = item.strip()
            if not piece:
                continue
            if not re.fullmatch(DOC_TYPE_PATTERN, piece):
                raise ValueError("Invalid docType value.")
            cleaned.append(piece)
        return cleaned or None


class SearchHit(BaseModel):
    sourceName: str
    sourceVersion: str
    sectionId: str
    sectionTitle: str
    page: str | int | None
    recordId: str
    text: str
    score: float
    docId: str
    chunkId: str
    licenceClass: str


class SearchResponse(BaseModel):
    results: list[SearchHit]
    bestScore: float
    belowThreshold: bool
    tenantId: str
    embedder: str
    topK: int
    threshold: float


class QueryRequest(BaseModel):
    question: str = Field(min_length=MIN_QUESTION_CHARS, max_length=MAX_QUESTION_CHARS)
    topK: int = Field(default=5, ge=1, le=10)
    docTypes: list[str] | None = None

    @field_validator("docTypes")
    @classmethod
    def validate_doc_types(cls, value: list[str] | None) -> list[str] | None:
        return SearchRequest.validate_doc_types(value)


class QueryResponse(BaseModel):
    refused: bool
    refusalReason: RefusalReason | None = None
    answer: str | None = None
    citations: list[dict[str, Any]] = Field(default_factory=list)
    retrieval: dict[str, Any] | None = None
    provider: dict[str, Any] | None = None


MAX_TARGET_TYPE_CHARS = 300
MIN_TARGET_TYPE_CHARS = 3
MAX_DETAILS_CHARS = 1_000
MAX_SUGGESTIONS = 5
DEFAULT_MAX_SUGGESTIONS = 3


class TechniquesRequest(BaseModel):
    """Suggest test techniques for a proof-of-concept or feature target."""

    targetType: str = Field(
        min_length=MIN_TARGET_TYPE_CHARS, max_length=MAX_TARGET_TYPE_CHARS
    )
    details: str | None = Field(default=None, max_length=MAX_DETAILS_CHARS)
    maxSuggestions: int = Field(
        default=DEFAULT_MAX_SUGGESTIONS, ge=1, le=MAX_SUGGESTIONS
    )

    @field_validator("details")
    @classmethod
    def empty_details_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class TechniquesResponse(BaseModel):
    refused: bool
    refusalReason: RefusalReason | None = None
    suggestions: list[dict[str, Any]] = Field(default_factory=list)
    provider: dict[str, Any] | None = None
    retrieval: dict[str, Any] | None = None
