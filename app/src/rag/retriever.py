"""Hybrid retriever: vector similarity plus FTS5, fused with RRF.

Bound to one ``TenantSqliteVecStore`` (one tenant file) for the lifetime of
the retriever. Results are LangChain ``Document`` objects with scores in
metadata.
"""

from __future__ import annotations

from typing import Any

from langchain_core.callbacks import CallbackManagerForRetrieverRun
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever

from app.src.rag.vector_store import TenantSqliteVecStore

DEFAULT_RRF_K = 60


def reciprocal_rank_fusion(
    rankings: list[list[str]],
    *,
    rrf_k: int = DEFAULT_RRF_K,
) -> list[tuple[str, float]]:
    """Merge ranked id lists with reciprocal rank fusion."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, doc_id in enumerate(ranking, start=1):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (rrf_k + rank)
    return sorted(scores.items(), key=lambda item: item[1], reverse=True)


class TenantHybridRetriever(BaseRetriever):
    """LangChain retriever over one tenant's vector + keyword indexes."""

    vector_store: TenantSqliteVecStore
    k: int = 5
    rrf_k: int = DEFAULT_RRF_K
    fetch_k: int | None = None
    allowed_doc_ids: set[str] | None = None

    model_config = {"arbitrary_types_allowed": True}

    def _get_relevant_documents(
        self,
        query: str,
        *,
        run_manager: CallbackManagerForRetrieverRun,
    ) -> list[Document]:
        return self.hybrid_search(query, k=self.k)

    def hybrid_search(self, query: str, k: int | None = None) -> list[Document]:
        """Run vector and FTS5 search, fuse with RRF, return Documents with scores."""
        top_k = self.k if k is None else k
        if top_k <= 0:
            return []
        fetch = self.fetch_k or max(top_k * 4, top_k)
        if self.allowed_doc_ids is not None:
            fetch = max(fetch, top_k * 4)

        vector_hits = self.vector_store.similarity_search_with_score(query, k=fetch)
        keyword_hits = self.vector_store.keyword_search_with_score(query, k=fetch)

        vector_ids = [
            str(document.metadata.get("id") or document.id)
            for document, _score in vector_hits
        ]
        keyword_ids = [
            str(document.metadata.get("id") or document.id)
            for document, _score in keyword_hits
        ]
        fused = reciprocal_rank_fusion([vector_ids, keyword_ids], rrf_k=self.rrf_k)

        by_id: dict[str, Document] = {}
        vector_scores: dict[str, float] = {}
        for document, score in vector_hits:
            doc_id = str(document.metadata.get("id") or document.id)
            vector_scores[doc_id] = float(score)
            if doc_id not in by_id:
                cloned = Document(
                    page_content=document.page_content,
                    metadata=dict(document.metadata),
                    id=document.id,
                )
                by_id[doc_id] = cloned
            by_id[doc_id].metadata["vector_score"] = float(score)
            previous = by_id[doc_id].metadata.get("channel_score")
            if previous is None or score > float(previous):
                by_id[doc_id].metadata["channel_score"] = score

        for document, score in keyword_hits:
            doc_id = str(document.metadata.get("id") or document.id)
            if doc_id not in by_id:
                cloned = Document(
                    page_content=document.page_content,
                    metadata=dict(document.metadata),
                    id=document.id,
                )
                by_id[doc_id] = cloned
            by_id[doc_id].metadata["keyword_score"] = float(score)
            previous = by_id[doc_id].metadata.get("channel_score")
            if previous is None or score > float(previous):
                by_id[doc_id].metadata["channel_score"] = score

        results: list[Document] = []
        for doc_id, rrf_score in fused:
            document = by_id.get(doc_id)
            if document is None:
                continue
            if self.allowed_doc_ids is not None:
                source_doc = str(document.metadata.get("doc_id") or "")
                if source_doc not in self.allowed_doc_ids:
                    continue
            document.metadata["score"] = rrf_score
            document.metadata["rrf_score"] = rrf_score
            if doc_id in vector_scores and "vector_score" not in document.metadata:
                document.metadata["vector_score"] = vector_scores[doc_id]
            results.append(document)
            if len(results) >= top_k:
                break
        return results

    def invoke_search(self, query: str, **kwargs: Any) -> list[Document]:
        """Convenience wrapper used by offline harnesses."""
        return self.hybrid_search(query, k=kwargs.get("k"))
