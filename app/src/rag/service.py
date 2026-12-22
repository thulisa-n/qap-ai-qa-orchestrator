"""In-process RAG operations used by the HTTP router and MCP server.

Keeps question and chunk text out of info-level logs. Offline mode
(``QAP_RAG_OFFLINE=1``) uses deterministic embedders and a grounded stub
chat so tests need no live model or network.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.messages import AIMessage, BaseMessage

from app.src.rag.chunker import ChunkMapError, chunk_text
from app.src.rag.embeddings import build_embeddings
from app.src.rag.grading import threshold_for_embedder
from app.src.rag.graph import run_query, run_technique_suggest
from app.src.rag.loader import (
    REFERENCE_STANDIN_TENANT,
    load_reference_standin_documents,
)
from app.src.rag.provider_policy import PRIVATE_LICENCE_CLASSES, SYNTHETIC
from app.src.rag.providers import FallbackChat, build_chat
from app.src.rag.retriever import TenantHybridRetriever
from app.src.rag.result import QueryResult, TechniqueResult
from app.src.rag.schemas import (
    SHORT_TEXT_CHARS,
    DocumentIngestRequest,
    SearchHit,
)
from app.src.rag.tenants import TenantError, TenantSpec, get_tenant, validate_tenant_id
from app.src.rag.techniques import offline_technique_payload
from app.src.rag.vector_store import TenantSqliteVecStore
from app.src.services.redaction_service import redact_sensitive_text

logger = logging.getLogger(__name__)

StoreFactory = Callable[[str], TenantSqliteVecStore]


class RagServiceError(Exception):
    """Domain error mapped to a generic HTTP response by the router."""

    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class OfflineGroundedChat:
    """Deterministic chat used only when ``QAP_RAG_OFFLINE`` is set."""

    def __init__(self, *, name: str = "offline", mode: str = "query"):
        self.name = name
        self.mode = mode
        self.calls = 0

    def invoke(self, messages: Sequence[BaseMessage] | str, **kwargs: Any) -> AIMessage:
        self.calls += 1
        text = messages if isinstance(messages, str) else _messages_to_text(messages)
        if self.mode == "techniques" or "suggestions" in text.lower()[:500]:
            return AIMessage(content=self._technique_reply(text))
        chunk_id, quote = _first_chunk_from_prompt(text)
        if not chunk_id or not quote:
            return AIMessage(
                content=json.dumps({"answerable": False, "answer": "", "claims": []})
            )
        answer = f"According to the sources, {quote[:80]} [C1]."
        return AIMessage(
            content=json.dumps(
                {
                    "answerable": True,
                    "answer": answer,
                    "claims": [{"chunk_id": chunk_id, "quote": quote[:SHORT_TEXT_CHARS]}],
                }
            )
        )

    def _technique_reply(self, text: str) -> str:
        documents = _documents_from_prompt(text)
        if not documents:
            return json.dumps({"answerable": False, "suggestions": []})
        # Out-of-scope targets in the stand-in guide should refuse.
        lowered = text.lower()
        # Stand-in FL-5.1 / FL-C.9 out-of-scope cues (target or retrieved text).
        if any(
            token in lowered
            for token in (
                "hardware burn-in",
                "radio protocol",
                "marketing copy",
                "world cup",
                "penetration",
                "accessibility audit",
                "performance tuning",
                "boarding",
                "kennel",
            )
        ):
            return json.dumps({"answerable": False, "suggestions": []})
        max_suggestions = 3
        match = re.search(r"at most (\d+) suggestions", lowered)
        if match:
            max_suggestions = max(1, min(5, int(match.group(1))))
        return offline_technique_payload(
            documents, max_suggestions=max_suggestions, answerable=True
        )


def _documents_from_prompt(text: str) -> list[Any]:
    """Rebuild minimal Document objects from the human prompt chunk headers."""
    from langchain_core.documents import Document

    documents: list[Document] = []
    for match in re.finditer(
        r"(chunk_id=([A-Za-z0-9_-]{8,});[^\n]*)\n<source>\n(.*?)\n</source>",
        text,
        re.DOTALL,
    ):
        header = match.group(1)
        chunk_id = match.group(2)
        body = match.group(3).strip()
        meta = {
            "id": chunk_id,
            "doc_id": _meta_field(header, "doc_id"),
            "source_name": _meta_field(header, "source"),
            "source_version": _meta_field(header, "version"),
            "section_id": _meta_field(header, "section"),
            "section_title": _meta_field(header, "section_title"),
            "record_id": _meta_field(header, "record"),
            "licence_class": "licensed_reference",
            "page": None,
        }
        # Infer a record id from the chunk body when the header left it blank.
        if not meta["record_id"]:
            record_match = re.search(
                r"\b((?:FL|REQ|TC|BUG)-[A-Z0-9]+(?:[.-][A-Z0-9]+)*)\b",
                body,
            )
            if record_match:
                meta["record_id"] = record_match.group(1)
        documents.append(Document(page_content=body, metadata=meta, id=chunk_id))
    return documents


def _meta_field(header: str, key: str) -> str:
    # Use a trailing boundary so ``section`` does not steal ``section_title``.
    match = re.search(rf"(?:^|;\s*){re.escape(key)}=([^;]*)", header)
    if match is None:
        return ""
    return match.group(1).strip()


def _messages_to_text(messages: Sequence[BaseMessage]) -> str:
    parts: list[str] = []
    for message in messages:
        content = getattr(message, "content", "")
        if isinstance(content, str):
            parts.append(content)
        else:
            parts.append(str(content))
    return "\n".join(parts)


_CHUNK_ID_RE = re.compile(r"chunk_id=([A-Za-z0-9_-]{8,})")
_SOURCE_BLOCK_RE = re.compile(r"<source>\n(.*?)\n</source>", re.DOTALL)


def _first_chunk_from_prompt(text: str) -> tuple[str, str]:
    """Pull the first retrieved chunk id and a short verbatim quote from the prompt."""
    match = _CHUNK_ID_RE.search(text)
    if match is None:
        return "", ""
    chunk_id = match.group(1)
    after = text[match.end() :]
    source = _SOURCE_BLOCK_RE.search(after)
    if source is not None:
        quote = source.group(1).strip()
    else:
        quote = re.sub(r"\s+", " ", after).strip()
    quote = quote[:SHORT_TEXT_CHARS].strip()
    if len(quote) < 8:
        return chunk_id, ""
    return chunk_id, quote


def offline_mode_enabled() -> bool:
    raw = (os.getenv("QAP_RAG_OFFLINE") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def index_root_override() -> Path | None:
    raw = (os.getenv("QAP_RAG_INDEX_ROOT") or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser().resolve()


def resolve_tenant(tenant_id: str | None) -> TenantSpec:
    """Validate and resolve a tenant; default ``default``."""
    key = (tenant_id or "").strip() or "default"
    try:
        validate_tenant_id(key)
        return get_tenant(key)
    except TenantError as exc:
        raise RagServiceError(str(exc), status_code=422) from exc


def _db_path_for(spec: TenantSpec) -> Path:
    override = index_root_override()
    if override is None:
        path = spec.db_path()
    else:
        # Keep private tenants under a private/ subdir so path layout stays clear.
        if spec.is_private:
            path = (override / "private" / f"{spec.tenant_id}.sqlite").resolve()
        else:
            path = (override / f"{spec.tenant_id}.sqlite").resolve()
    _assert_path_inside_allowed(path, override, spec)
    return path


def _assert_path_inside_allowed(
    path: Path, override: Path | None, spec: TenantSpec
) -> None:
    """Refuse any resolved path that escapes the tenant storage directory."""
    if override is not None:
        root = override
    else:
        from app.src.rag.loader import repo_root

        root = (repo_root() / ("data/private/index" if spec.is_private else "data/index")).resolve()
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise RagServiceError("Invalid tenant storage path.", status_code=422) from exc


def build_store(
    tenant_id: str,
    *,
    embeddings: Embeddings | None = None,
    force_python_fallback: bool | None = None,
) -> TenantSqliteVecStore:
    """Open (or create) the SQLite store for ``tenant_id``."""
    spec = resolve_tenant(tenant_id)
    if embeddings is None:
        embeddings = _embeddings_for(spec.licence_class)
    fallback = offline_mode_enabled() if force_python_fallback is None else force_python_fallback
    embedder_id = None
    if offline_mode_enabled() and hasattr(embeddings, "dim"):
        embedder_id = "fixture:counting"
    return TenantSqliteVecStore(
        _db_path_for(spec),
        embeddings,
        tenant_id=spec.tenant_id,
        licence_class=spec.licence_class,
        force_python_fallback=fallback,
        embedder_id=embedder_id,
    )


def _embeddings_for(licence_class: str) -> Embeddings:
    if offline_mode_enabled():
        from app.src.rag.offline_harness import CountingEmbeddings

        return CountingEmbeddings()
    return build_embeddings(licence_class)


def _chat_for(licence_class: str, *, mode: str = "query") -> FallbackChat:
    if offline_mode_enabled():
        stub = OfflineGroundedChat(mode=mode)
        return build_chat(
            licence_class,
            gemini_factory=lambda _model: stub,
            ollama_factory=lambda _model: stub,
        )
    return build_chat(licence_class)


def seed_reference_standin(
    *,
    tenant_id: str = REFERENCE_STANDIN_TENANT,
    store: TenantSqliteVecStore | None = None,
) -> dict[str, Any]:
    """Chunk and index the synthetic stand-in reference corpus into a private tenant.

    Used by offline tests and local demos. Never writes ISTQB content; the
    stand-in files under ``app/rag_samples/reference-standin/`` are original.
    """
    spec = resolve_tenant(tenant_id)
    if spec.licence_class not in PRIVATE_LICENCE_CLASSES:
        raise RagServiceError(
            "Reference stand-in seeding requires a reference tenant.",
            status_code=422,
        )
    owned = store is None
    store = store or build_store(spec.tenant_id)
    try:
        documents = load_reference_standin_documents()
        total_chunks = 0
        for document in documents:
            doc_id = str(document.metadata.get("doc_id") or "")
            if not doc_id:
                continue
            if store.get_document(doc_id) is not None:
                store.delete_document(doc_id)
            try:
                chunks = chunk_text(document.page_content, dict(document.metadata))
            except (ChunkMapError, ValueError) as exc:
                raise RagServiceError(
                    "Reference stand-in document could not be chunked.",
                    status_code=422,
                ) from exc
            store.add_documents(chunks)
            updated_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            store.upsert_document_registry(
                doc_id=doc_id,
                source_name=str(document.metadata.get("source_name") or ""),
                source_version=str(document.metadata.get("source_version") or ""),
                source_date=str(document.metadata.get("source_date") or ""),
                licence_class=str(document.metadata.get("licence_class") or ""),
                doc_type="reference",
                source_file_hash=str(document.metadata.get("source_file_hash") or ""),
                chunk_count=len(chunks),
                updated_at=updated_at,
            )
            total_chunks += len(chunks)
        logger.info(
            "RAG stand-in seed tenant=%s docs=%s chunks=%s",
            spec.tenant_id,
            len(documents),
            total_chunks,
        )
        return {
            "tenantId": spec.tenant_id,
            "documentCount": len(documents),
            "chunkCount": total_chunks,
        }
    finally:
        if owned:
            store.close()


def ingest_document(
    request: DocumentIngestRequest,
    *,
    tenant_id: str | None = None,
    store: TenantSqliteVecStore | None = None,
) -> dict[str, Any]:
    """Chunk and index one synthetic document, replacing any prior version."""
    spec = resolve_tenant(tenant_id)
    if spec.licence_class in PRIVATE_LICENCE_CLASSES:
        raise RagServiceError(
            "This tenant only accepts documents through the local ingest command.",
            status_code=422,
        )
    if request.licenceClass in PRIVATE_LICENCE_CLASSES:
        raise RagServiceError(
            "Private licence classes cannot be ingested through this API.",
            status_code=422,
        )
    if request.licenceClass != SYNTHETIC or spec.licence_class != SYNTHETIC:
        raise RagServiceError(
            "Only synthetic documents may be ingested through this API.",
            status_code=422,
        )

    owned = store is None
    store = store or build_store(spec.tenant_id)
    try:
        replaced = store.get_document(request.docId) is not None
        if replaced:
            store.delete_document(request.docId)

        redacted = redact_sensitive_text(request.text)
        source_hash = hashlib.sha256(redacted.encode("utf-8")).hexdigest()
        try:
            chunks = chunk_text(
                redacted,
                {
                    "tenant_id": spec.tenant_id,
                    "doc_id": request.docId,
                    "source_name": request.sourceName,
                    "source_version": request.sourceVersion,
                    "source_date": request.sourceDate,
                    "licence_class": SYNTHETIC,
                    "copyright_holder": "",
                    "source_file_hash": source_hash,
                },
            )
        except (ChunkMapError, ValueError) as exc:
            raise RagServiceError("Document could not be chunked.", status_code=422) from exc

        store.add_documents(chunks)
        updated_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        store.upsert_document_registry(
            doc_id=request.docId,
            source_name=request.sourceName,
            source_version=request.sourceVersion,
            source_date=request.sourceDate,
            licence_class=SYNTHETIC,
            doc_type=request.docType or "",
            source_file_hash=source_hash,
            chunk_count=len(chunks),
            updated_at=updated_at,
        )
        logger.info(
            "RAG ingest tenant=%s doc_id=%s chunks=%s replaced=%s",
            spec.tenant_id,
            request.docId,
            len(chunks),
            replaced,
        )
        return {
            "docId": request.docId,
            "tenantId": spec.tenant_id,
            "chunkCount": len(chunks),
            "replaced": replaced,
            "sourceName": request.sourceName,
            "sourceVersion": request.sourceVersion,
            "licenceClass": SYNTHETIC,
            "docType": request.docType,
        }
    finally:
        if owned:
            store.close()


def list_documents(*, tenant_id: str | None = None) -> dict[str, Any]:
    spec = resolve_tenant(tenant_id)
    with build_store(spec.tenant_id) as store:
        return {"tenantId": spec.tenant_id, "documents": store.list_documents()}


def delete_document(doc_id: str, *, tenant_id: str | None = None) -> None:
    """Remove a document from this tenant only. Missing ids raise 404."""
    if not doc_id or not re.fullmatch(r"^[a-z0-9][a-z0-9._-]{0,127}$", doc_id):
        raise RagServiceError("Invalid document id.", status_code=422)
    spec = resolve_tenant(tenant_id)
    with build_store(spec.tenant_id) as store:
        removed = store.delete_document(doc_id)
    if not removed:
        # Same 404 for unknown docs and docs that only exist in another tenant.
        raise RagServiceError("Document not found.", status_code=404)
    logger.info("RAG delete tenant=%s doc_id=%s", spec.tenant_id, doc_id)


def search_documents(
    query: str,
    *,
    tenant_id: str | None = None,
    top_k: int = 5,
    doc_types: Sequence[str] | None = None,
    store: TenantSqliteVecStore | None = None,
) -> dict[str, Any]:
    """Hybrid retrieval only — no model call."""
    spec = resolve_tenant(tenant_id)
    owned = store is None
    store = store or build_store(spec.tenant_id)
    try:
        retriever = TenantHybridRetriever(vector_store=store, k=top_k)
        # Fetch extra when filtering by doc type so the final list can still fill top_k.
        fetch_k = top_k * 4 if doc_types else top_k
        documents = retriever.hybrid_search(query, k=fetch_k)
        if doc_types:
            allowed = store.document_ids_for_types(list(doc_types))
            documents = [
                document
                for document in documents
                if str(document.metadata.get("doc_id") or "") in allowed
            ][:top_k]
        else:
            documents = documents[:top_k]

        embedder_id = store.embedder_id
        threshold = threshold_for_embedder(embedder_id)
        hits = [_hit_from_document(document) for document in documents]
        best = max((hit.score for hit in hits), default=0.0)
        return {
            "results": [hit.model_dump() for hit in hits],
            "bestScore": best,
            "belowThreshold": best < threshold,
            "tenantId": spec.tenant_id,
            "embedder": embedder_id,
            "topK": top_k,
            "threshold": threshold,
        }
    finally:
        if owned:
            store.close()


def query_documents(
    question: str,
    *,
    tenant_id: str | None = None,
    top_k: int = 5,
    doc_types: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run the answer graph; return answered or refused payload."""
    spec = resolve_tenant(tenant_id)
    store = build_store(spec.tenant_id)
    try:
        allowed: set[str] | None = None
        if doc_types:
            allowed = store.document_ids_for_types(list(doc_types))
            if not allowed:
                from app.src.rag.result import RetrievalInfo, refused_result

                threshold = threshold_for_embedder(store.embedder_id)
                return refused_result(
                    "no_relevant_sources",
                    retrieval=RetrievalInfo(
                        top_k=top_k,
                        best_score=0.0,
                        threshold=threshold,
                        embedder=store.embedder_id,
                    ),
                ).to_dict()

        chat = _chat_for(spec.licence_class)
        result: QueryResult = run_query(
            question,
            tenant_id=spec.tenant_id,
            top_k=top_k,
            store_factory=lambda _tid, _store=store: _store,
            chat_override=chat,
            embedder_id=store.embedder_id,
            allowed_doc_ids=allowed,
        )
        logger.info(
            "RAG query tenant=%s refused=%s reason=%s",
            spec.tenant_id,
            result.refused,
            result.refusal_reason,
        )
        return result.to_dict()
    finally:
        store.close()


def _hit_from_document(document: Document) -> SearchHit:
    meta = document.metadata
    page = meta.get("page")
    if page in ("", None):
        page_value: str | int | None = None
    else:
        page_value = page
    text = document.page_content
    if len(text) > SHORT_TEXT_CHARS:
        text = text[:SHORT_TEXT_CHARS]
    score_raw = meta.get("score", meta.get("vector_score", 0.0))
    try:
        score = float(score_raw)
    except (TypeError, ValueError):
        score = 0.0
    return SearchHit(
        sourceName=str(meta.get("source_name") or ""),
        sourceVersion=str(meta.get("source_version") or ""),
        sectionId=str(meta.get("section_id") or ""),
        sectionTitle=str(meta.get("section_title") or ""),
        page=page_value if not isinstance(page_value, str) or page_value else None,
        recordId=str(meta.get("record_id") or ""),
        text=text,
        score=score,
        docId=str(meta.get("doc_id") or ""),
        chunkId=str(meta.get("id") or document.id or ""),
        licenceClass=str(meta.get("licence_class") or ""),
    )


def suggest_techniques(
    target_type: str,
    *,
    details: str | None = None,
    max_suggestions: int = 3,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Suggest cited test techniques over a reference tenant only.

    Synthetic demo tenants are refused. Never writes, decides, or changes a
    governance gate. Operates only over reference libraries.
    """
    spec = resolve_tenant(tenant_id)
    if spec.licence_class not in PRIVATE_LICENCE_CLASSES:
        raise RagServiceError(
            "Technique suggestions are limited to reference tenants.",
            status_code=422,
        )
    store = build_store(spec.tenant_id)
    try:
        chat = _chat_for(spec.licence_class, mode="techniques")
        result: TechniqueResult = run_technique_suggest(
            target_type,
            details=details,
            tenant_id=spec.tenant_id,
            max_suggestions=max_suggestions,
            store_factory=lambda _tid, _store=store: _store,
            chat_override=chat,
            embedder_id=store.embedder_id,
        )
        logger.info(
            "RAG techniques tenant=%s refused=%s reason=%s suggestions=%s",
            spec.tenant_id,
            result.refused,
            result.refusal_reason,
            len(result.suggestions),
        )
        return result.to_dict()
    finally:
        store.close()


def mcp_tenant_from_env() -> str:
    """Resolve ``QAP_MCP_TENANT`` (default ``default``) once at MCP start-up."""
    raw = (os.getenv("QAP_MCP_TENANT") or "default").strip() or "default"
    try:
        return get_tenant(raw).tenant_id
    except TenantError as exc:
        raise SystemExit(f"QAP_MCP_TENANT is invalid: {exc}") from exc
