"""FastAPI routes under ``/rag``.

Lives inside ``app/src/rag/`` so the import boundary stays intact. ``app.py``
mounts this router through ``importlib`` rather than a static RAG import.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Header, HTTPException

from app.src.rag.schemas import (
    DocumentIngestRequest,
    DocumentIngestResponse,
    DocumentListResponse,
    QueryRequest,
    QueryResponse,
    SearchRequest,
    SearchResponse,
    TechniquesRequest,
    TechniquesResponse,
)
from app.src.rag.service import (
    RagServiceError,
    delete_document,
    ingest_document,
    list_documents,
    query_documents,
    search_documents,
    suggest_techniques,
)
from app.src.security import require_api_key

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/rag", tags=["rag"], dependencies=[Depends(require_api_key)])


def _tenant_header(
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
) -> str | None:
    if x_tenant_id is None:
        return None
    cleaned = x_tenant_id.strip()
    return cleaned or None


def _raise_service_error(exc: RagServiceError) -> None:
    # Generic client-facing detail; avoid leaking internals.
    detail = {
        401: "Unauthorized",
        404: "Not Found",
        413: "Request body too large.",
        422: "Invalid request.",
    }.get(exc.status_code, "Request failed.")
    if exc.status_code == 422 and exc.message:
        # Validation-style domain errors stay short and generic.
        detail = "Invalid request."
    raise HTTPException(status_code=exc.status_code, detail=detail) from exc


@router.post("/documents", response_model=DocumentIngestResponse)
def post_document(
    body: DocumentIngestRequest,
    tenant_id: str | None = Depends(_tenant_header),
) -> DocumentIngestResponse:
    try:
        payload = ingest_document(body, tenant_id=tenant_id)
    except RagServiceError as exc:
        _raise_service_error(exc)
    return DocumentIngestResponse(**payload)


@router.get("/documents", response_model=DocumentListResponse)
def get_documents(
    tenant_id: str | None = Depends(_tenant_header),
) -> DocumentListResponse:
    try:
        payload = list_documents(tenant_id=tenant_id)
    except RagServiceError as exc:
        _raise_service_error(exc)
    return DocumentListResponse(**payload)


@router.delete("/documents/{doc_id}", status_code=204)
def remove_document(
    doc_id: str,
    tenant_id: str | None = Depends(_tenant_header),
) -> None:
    try:
        delete_document(doc_id, tenant_id=tenant_id)
    except RagServiceError as exc:
        _raise_service_error(exc)


@router.post("/search", response_model=SearchResponse)
def post_search(
    body: SearchRequest,
    tenant_id: str | None = Depends(_tenant_header),
) -> SearchResponse:
    try:
        payload = search_documents(
            body.query,
            tenant_id=tenant_id,
            top_k=body.topK,
            doc_types=body.docTypes,
        )
    except RagServiceError as exc:
        _raise_service_error(exc)
    logger.info(
        "RAG search tenant=%s hits=%s below_threshold=%s",
        payload.get("tenantId"),
        len(payload.get("results") or []),
        payload.get("belowThreshold"),
    )
    return SearchResponse(**payload)


@router.post("/query", response_model=QueryResponse)
def post_query(
    body: QueryRequest,
    tenant_id: str | None = Depends(_tenant_header),
) -> QueryResponse:
    try:
        payload = query_documents(
            body.question,
            tenant_id=tenant_id,
            top_k=body.topK,
            doc_types=body.docTypes,
        )
    except RagServiceError as exc:
        _raise_service_error(exc)
    return QueryResponse(**payload)


@router.post("/techniques", response_model=TechniquesResponse)
def post_techniques(
    body: TechniquesRequest,
    tenant_id: str | None = Depends(_tenant_header),
) -> TechniquesResponse:
    try:
        payload = suggest_techniques(
            body.targetType,
            details=body.details,
            max_suggestions=body.maxSuggestions,
            tenant_id=tenant_id,
        )
    except RagServiceError as exc:
        _raise_service_error(exc)
    return TechniquesResponse(**payload)
