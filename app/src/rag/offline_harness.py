"""JSON stdin harness for offline PR 3 pytest checks.

``app/tests`` must not import ``app.src.rag`` (import guard). Tests drive this
module with ``python -m app.src.rag.offline_harness`` instead. No network and
no live model calls: embeddings are deterministic fakes.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Any, Sequence

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings

from app.src.rag.embeddings import build_embeddings
from app.src.rag.provider_policy import (
    PRIVATE_LICENCE_CLASSES,
    ProviderPolicyError,
    allowed_chat_models,
    allowed_embedders,
    assert_provider_allowed,
    gemini_allowed,
)
from app.src.rag.retriever import TenantHybridRetriever
from app.src.rag.tenants import TENANTS
from app.src.rag.vector_store import EMBED_BATCH_SIZE, TenantSqliteVecStore


class CountingEmbeddings(Embeddings):
    """Deterministic embedder that records how many batches were requested."""

    def __init__(self, dim: int = 8):
        self.dim = dim
        self.document_calls = 0
        self.query_calls = 0
        self.documents_embedded = 0
        self.document_batch_sizes: list[int] = []

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.document_calls += 1
        self.documents_embedded += len(texts)
        self.document_batch_sizes.append(len(texts))
        return [self._embed(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        self.query_calls += 1
        return self._embed(text)

    def _embed(self, text: str) -> list[float]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        values = [((digest[index % len(digest)] / 255.0) * 2.0) - 1.0 for index in range(self.dim)]
        lowered = text.lower()
        if "grooming" in lowered or "cancellation" in lowered:
            values[0] = 0.95
            values[1] = 0.05
        if "booknook" in lowered or "reading-room" in lowered or "lamp" in lowered:
            values[0] = 0.05
            values[1] = 0.95
        if "deposit" in lowered:
            values[2] = 0.9
        # Synthetic technique stand-in cues so offline technique tests clear gate 1.
        if any(
            token in lowered
            for token in (
                "equivalence",
                "partition",
                "boundary",
                "price band",
                "price bands",
                "decision table",
                "state transition",
                "technique",
                "notice window",
                "credit band",
            )
        ):
            values[3] = 0.95
            values[4] = 0.15
        if any(
            token in lowered
            for token in (
                "hardware burn-in",
                "radio protocol",
                "marketing copy",
                "world cup",
            )
        ):
            values[5] = 0.95
            values[3] = -0.2
        norm = math.sqrt(sum(item * item for item in values)) or 1.0
        return [item / norm for item in values]


class RecordingGemini(Embeddings):
    """Stand-in that records construction; used to prove private tenants skip it."""

    constructed = 0
    called = 0

    def __init__(self, model: str):
        type(self).constructed += 1
        self.model = model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        type(self).called += 1
        raise RuntimeError("Gemini unavailable in offline harness.")

    def embed_query(self, text: str) -> list[float]:
        type(self).called += 1
        raise RuntimeError("Gemini unavailable in offline harness.")


def _metadata(
    *,
    tenant_id: str,
    doc_id: str,
    source_name: str,
    text: str,
    licence_class: str = "synthetic",
    **extra: Any,
) -> dict[str, Any]:
    return {
        "tenant_id": tenant_id,
        "doc_id": doc_id,
        "source_name": source_name,
        "source_version": "v1",
        "source_date": "2026-11-02",
        "section_id": extra.get("section_id", ""),
        "section_title": extra.get("section_title", ""),
        "heading_path": extra.get("heading_path", ""),
        "page": extra.get("page", ""),
        "record_id": extra.get("record_id", ""),
        "licence_class": licence_class,
        "copyright_holder": extra.get("copyright_holder", ""),
        "source_file_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "char_start": extra.get("char_start", 0),
        "char_end": extra.get("char_end", len(text)),
        "content_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def _petpal_chunks() -> list[dict[str, Any]]:
    texts = [
        (
            "REQ-BOOK-03",
            "The grooming cancellation window is 24 hours before the appointment start.",
        ),
        (
            "REQ-BOOK-04",
            "A grooming booking holds a deposit of 15 studio credits.",
        ),
        (
            "TC-014",
            "Grooming cancellation window covers REQ-BOOK-03 for Clover at Maple Whisker Studio.",
        ),
    ]
    chunks = []
    for index, (record_id, text) in enumerate(texts):
        meta = _metadata(
            tenant_id="default",
            doc_id="petpal-fixture",
            source_name="PetPal Appointments fixture",
            text=text,
            record_id=record_id,
            char_start=index * 100,
            char_end=index * 100 + len(text),
        )
        chunks.append({"page_content": text, "metadata": meta})
    return chunks


def _booknook_chunks() -> list[dict[str, Any]]:
    texts = [
        (
            "REQ-ROOM-01",
            "BookNook members reserve a chair and a lamp in the reading-room.",
        ),
        (
            "REQ-ROOM-02",
            "The reading-room closes when the last lamp is returned.",
        ),
    ]
    chunks = []
    for index, (record_id, text) in enumerate(texts):
        meta = _metadata(
            tenant_id="booknook",
            doc_id="booknook-fixture",
            source_name="BookNook fixture",
            text=text,
            record_id=record_id,
            char_start=index * 100,
            char_end=index * 100 + len(text),
        )
        chunks.append({"page_content": text, "metadata": meta})
    return chunks


def _vectors_for(chunks: Sequence[dict[str, Any]], embedder: CountingEmbeddings) -> list[list[float]]:
    return embedder.embed_documents([chunk["page_content"] for chunk in chunks])


def _as_documents(chunks: Sequence[dict[str, Any]]) -> list[Document]:
    return [
        Document(page_content=chunk["page_content"], metadata=chunk["metadata"])
        for chunk in chunks
    ]


def _write_fixture(
    path: Path,
    tenant_id: str,
    chunks: list[dict[str, Any]],
    vectors: list[list[float]],
) -> None:
    payload = {
        "tenant_id": tenant_id,
        "licence_class": "synthetic",
        "embedder_id": "fixture:synthetic",
        "chunks": [
            {
                "id": chunk["metadata"]["content_hash"],
                "page_content": chunk["page_content"],
                "metadata": chunk["metadata"],
                "embedding": vector,
            }
            for chunk, vector in zip(chunks, vectors, strict=True)
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def mode_content_hash_cache(payload: dict[str, Any]) -> dict[str, Any]:
    db_path = Path(payload["db_path"])
    embedder = CountingEmbeddings()
    chunks = _as_documents(_petpal_chunks())
    store = TenantSqliteVecStore(
        db_path,
        embedder,
        tenant_id="default",
        licence_class="synthetic",
        force_python_fallback=True,
    )
    first_ids = store.add_documents(chunks)
    first_calls = embedder.document_calls
    first_docs = embedder.documents_embedded
    second_ids = store.add_documents(chunks)
    second_calls = embedder.document_calls - first_calls
    second_docs = embedder.documents_embedded - first_docs
    reused = store.reused_chunks
    store.close()
    return {
        "first_ids": first_ids,
        "second_ids": second_ids,
        "first_document_calls": first_calls,
        "second_document_calls": second_calls,
        "first_documents_embedded": first_docs,
        "second_documents_embedded": second_docs,
        "reused_chunks": reused,
    }


def mode_embed_batching(payload: dict[str, Any]) -> dict[str, Any]:
    """Add more than EMBED_BATCH_SIZE distinct texts; report batch call sizes."""
    db_path = Path(payload["db_path"])
    batch_size = int(payload.get("embed_batch_size", EMBED_BATCH_SIZE))
    count = int(payload.get("text_count", batch_size + 5))
    embedder = CountingEmbeddings()
    store = TenantSqliteVecStore(
        db_path,
        embedder,
        tenant_id="default",
        licence_class="synthetic",
        force_python_fallback=True,
    )
    texts = [f"synthetic batch chunk {index:04d} unique content" for index in range(count)]
    metadatas = [
        _metadata(
            tenant_id="default",
            doc_id="batch-fixture",
            source_name="Batch fixture",
            text=text,
            record_id=f"BATCH-{index:04d}",
            char_start=index * 40,
            char_end=index * 40 + len(text),
        )
        for index, text in enumerate(texts)
    ]
    ids = store.add_texts(texts, metadatas, embed_batch_size=batch_size)
    stored = store.count()
    store.close()
    return {
        "embed_batch_size": batch_size,
        "text_count": count,
        "ids": ids,
        "ids_len": len(ids),
        "stored_count": stored,
        "document_calls": embedder.document_calls,
        "documents_embedded": embedder.documents_embedded,
        "document_batch_sizes": embedder.document_batch_sizes,
        "max_batch_size": max(embedder.document_batch_sizes) if embedder.document_batch_sizes else 0,
    }


def mode_in_call_content_hash_dedupe(payload: dict[str, Any]) -> dict[str, Any]:
    """Duplicate texts in one add_texts/add_documents call must not IntegrityError."""
    db_path = Path(payload["db_path"])
    use_documents = bool(payload.get("use_documents", False))
    embedder = CountingEmbeddings()
    store = TenantSqliteVecStore(
        db_path,
        embedder,
        tenant_id="default",
        licence_class="synthetic",
        force_python_fallback=True,
    )
    shared = "identical synthetic chunk body for in-call dedupe"
    unique = "distinct synthetic chunk body for in-call dedupe"
    texts = [shared, unique, shared]
    metadatas = [
        _metadata(
            tenant_id="default",
            doc_id="dedupe-fixture",
            source_name="Dedupe fixture",
            text=text,
            record_id=f"DEDUP-{index}",
            char_start=index * 80,
            char_end=index * 80 + len(text),
        )
        for index, text in enumerate(texts)
    ]
    error: str | None = None
    ids: list[str] = []
    try:
        if use_documents:
            documents = [
                Document(page_content=text, metadata=meta)
                for text, meta in zip(texts, metadatas, strict=True)
            ]
            ids = store.add_documents(documents)
        else:
            ids = store.add_texts(texts, metadatas)
    except Exception as exc:  # noqa: BLE001 - reported to pytest
        error = f"{type(exc).__name__}: {exc}"
    stored = store.count()
    store.close()
    return {
        "use_documents": use_documents,
        "error": error,
        "ids": ids,
        "ids_len": len(ids),
        "input_len": len(texts),
        "stored_count": stored,
        "document_calls": embedder.document_calls,
        "documents_embedded": embedder.documents_embedded,
        "document_batch_sizes": embedder.document_batch_sizes,
        "ids_align": ids[0] == ids[2] if len(ids) == 3 else False,
        "unique_id_count": len(set(ids)),
    }


def mode_hybrid_search(payload: dict[str, Any]) -> dict[str, Any]:
    db_path = Path(payload["db_path"])
    force_python = bool(payload.get("force_python_fallback", False))
    fixture_path = Path(payload["fixture_path"]) if payload.get("fixture_path") else None
    embedder = CountingEmbeddings()
    if fixture_path is not None:
        store = TenantSqliteVecStore.from_fixture(
            fixture_path,
            embedder,
            db_path=db_path,
            force_python_fallback=force_python,
        )
    else:
        chunks = _petpal_chunks()
        vectors = _vectors_for(chunks, CountingEmbeddings())
        store = TenantSqliteVecStore(
            db_path,
            embedder,
            tenant_id="default",
            licence_class="synthetic",
            force_python_fallback=force_python,
            embedder_id="fixture:synthetic",
        )
        store.add_documents(_as_documents(chunks), embeddings=vectors)
    backend = store.vector_backend
    retriever = TenantHybridRetriever(vector_store=store, k=int(payload.get("k", 3)))
    query = payload.get("query", "grooming cancellation window")
    docs = retriever.hybrid_search(query)
    store.close()
    return {
        "vector_backend": backend,
        "force_python_fallback": force_python,
        "query": query,
        "count": len(docs),
        "results": [
            {
                "id": document.metadata.get("id"),
                "record_id": document.metadata.get("record_id"),
                "tenant_id": document.metadata.get("tenant_id"),
                "score": document.metadata.get("score"),
                "text": document.page_content,
            }
            for document in docs
        ],
    }


def mode_tenant_isolation(payload: dict[str, Any]) -> dict[str, Any]:
    root = Path(payload["work_root"])
    petpal_db = root / "default.sqlite"
    booknook_db = root / "booknook.sqlite"
    embedder = CountingEmbeddings()
    petpal = TenantSqliteVecStore(
        petpal_db,
        embedder,
        tenant_id="default",
        licence_class="synthetic",
        force_python_fallback=True,
    )
    booknook = TenantSqliteVecStore(
        booknook_db,
        embedder,
        tenant_id="booknook",
        licence_class="synthetic",
        force_python_fallback=True,
    )
    petpal.add_documents(_as_documents(_petpal_chunks()))
    booknook.add_documents(_as_documents(_booknook_chunks()))
    petpal_count = petpal.count()
    booknook_count = booknook.count()
    petpal_retriever = TenantHybridRetriever(vector_store=petpal, k=5)
    booknook_retriever = TenantHybridRetriever(vector_store=booknook, k=5)
    petpal_hits = petpal_retriever.hybrid_search("grooming cancellation window")
    booknook_hits = booknook_retriever.hybrid_search("reading-room lamp chair")
    petpal_on_booknook_query = petpal_retriever.hybrid_search("BookNook reading-room lamp")
    booknook_on_petpal_query = booknook_retriever.hybrid_search("grooming cancellation window")
    petpal.close()
    booknook.close()
    return {
        "petpal_tenants": sorted({doc.metadata["tenant_id"] for doc in petpal_hits}),
        "booknook_tenants": sorted({doc.metadata["tenant_id"] for doc in booknook_hits}),
        "petpal_foreign_chunks": [
            doc.metadata.get("record_id")
            for doc in petpal_on_booknook_query
            if doc.metadata.get("tenant_id") == "booknook"
            or "BookNook" in doc.page_content
            or "reading-room" in doc.page_content
        ],
        "booknook_foreign_chunks": [
            doc.metadata.get("record_id")
            for doc in booknook_on_petpal_query
            if doc.metadata.get("tenant_id") == "default"
            or "grooming" in doc.page_content.lower()
        ],
        "petpal_count": petpal_count,
        "booknook_count": booknook_count,
    }


def mode_provider_policy(_payload: dict[str, Any]) -> dict[str, Any]:
    ollama = CountingEmbeddings()

    def gemini_factory(model: str) -> Embeddings:
        return RecordingGemini(model)

    def ollama_factory(model: str) -> Embeddings:
        return ollama

    RecordingGemini.constructed = 0
    RecordingGemini.called = 0
    private_results = {}
    for licence in sorted(PRIVATE_LICENCE_CLASSES):
        if gemini_allowed(licence):
            raise RuntimeError(
                f"Gemini must be disallowed for private licence {licence!r}"
            )
        embedders = allowed_embedders(licence)
        chats = allowed_chat_models(licence)
        try:
            assert_provider_allowed(licence, "gemini")
            gemini_assert = "allowed"
        except ProviderPolicyError as exc:
            gemini_assert = str(exc)
        built = build_embeddings(
            licence,
            gemini_factory=gemini_factory,
            ollama_factory=ollama_factory,
        )
        vectors = built.embed_documents(["private local notes only"])
        private_results[licence] = {
            "embedder_providers": [ref.provider for ref in embedders],
            "chat_providers": [ref.provider for ref in chats],
            "gemini_assert": gemini_assert,
            "embedder_ids": list(built.embedder_ids),
            "vector_dim": len(vectors[0]),
            "last_embedder_id": built.last_embedder_id,
        }
    private_gemini_constructed = RecordingGemini.constructed
    private_gemini_called = RecordingGemini.called

    RecordingGemini.constructed = 0
    RecordingGemini.called = 0
    synthetic = build_embeddings(
        "synthetic",
        gemini_factory=gemini_factory,
        ollama_factory=ollama_factory,
    )
    synthetic_ids = list(synthetic.embedder_ids)
    # Gemini raises; FallbackEmbeddings must move to Ollama.
    synthetic.embed_documents(["synthetic petpal text"])
    return {
        "private": private_results,
        "gemini_constructed_for_private_build": private_gemini_constructed,
        "gemini_called_for_private": private_gemini_called,
        "synthetic_embedder_ids": synthetic_ids,
        "synthetic_gemini_constructed": RecordingGemini.constructed,
        "synthetic_gemini_called": RecordingGemini.called,
        "synthetic_last_embedder_id": synthetic.last_embedder_id,
        "synthetic_fallback_used": synthetic.fallback_used,
        "tenants": {
            tenant_id: {
                "licence_class": spec.licence_class,
                "db_relative": spec.db_relative,
                "is_private": spec.is_private,
            }
            for tenant_id, spec in TENANTS.items()
        },
    }


def mode_write_fixtures(payload: dict[str, Any]) -> dict[str, Any]:
    out_dir = Path(payload["out_dir"])
    petpal = _petpal_chunks()
    booknook = _booknook_chunks()
    petpal_path = out_dir / "petpal_vectors.json"
    booknook_path = out_dir / "booknook_vectors.json"
    _write_fixture(petpal_path, "default", petpal, _vectors_for(petpal, CountingEmbeddings()))
    _write_fixture(
        booknook_path,
        "booknook",
        booknook,
        _vectors_for(booknook, CountingEmbeddings()),
    )
    return {
        "petpal_fixture": str(petpal_path),
        "booknook_fixture": str(booknook_path),
        "petpal_chunks": len(petpal),
        "booknook_chunks": len(booknook),
    }


def mode_index_via_ingest(payload: dict[str, Any]) -> dict[str, Any]:
    from app.src.rag.ingest_local import ingest_file

    source = Path(payload["file"])
    root = Path(payload["repo_root"])
    embedder = CountingEmbeddings()
    first = ingest_file(
        source,
        repo_root=root,
        licence_class=payload.get("licence_class"),
        index=True,
        embeddings=embedder,
        force_python_fallback=True,
    )
    first_calls = embedder.document_calls
    second = ingest_file(
        source,
        repo_root=root,
        licence_class=payload.get("licence_class"),
        index=True,
        embeddings=embedder,
        force_python_fallback=True,
    )
    return {
        "first_index": first.get("index"),
        "second_index": second.get("index"),
        "first_document_calls": first_calls,
        "second_document_calls": embedder.document_calls - first_calls,
        "tenant_id": first.get("tenant_id"),
        "chunk_count": first.get("chunk_count"),
    }


def mode_loader_symlink_reject(payload: dict[str, Any]) -> dict[str, Any]:
    from app.src.rag.loader import LoaderError, load_sample_documents

    root = Path(payload["repo_root"])
    try:
        load_sample_documents(root)
    except LoaderError as exc:
        return {"ok": False, "error": str(exc)}
    raise RuntimeError("expected LoaderError for symlink sample tree")


def mode_loader_walk_skips_symlinks(payload: dict[str, Any]) -> dict[str, Any]:
    from app.src.rag.loader import iter_files

    root = Path(payload["root"])
    paths = [str(path.relative_to(root)) for path in iter_files(root)]
    return {"paths": paths}


def mode_chunker_limits(payload: dict[str, Any]) -> dict[str, Any]:
    from app.src.rag import chunker

    if "max_source_chars" in payload:
        chunker.MAX_SOURCE_CHARS = int(payload["max_source_chars"])
    if "max_chunk_count" in payload:
        chunker.MAX_CHUNK_COUNT = int(payload["max_chunk_count"])
    metadata = payload.get("metadata") or {
        "tenant_id": "default",
        "doc_id": "fixture",
        "source_name": "Fixture",
        "source_version": "v1",
        "source_date": "2026-11-02",
    }
    try:
        chunks = chunker.chunk_text(payload.get("text", ""), metadata)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "chunk_count": len(chunks)}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"{path} line {line_no} is not valid JSON: {exc}") from exc
        if not isinstance(row, dict):
            raise RuntimeError(f"{path} line {line_no} must be a JSON object")
        rows.append(row)
    return rows


def _ranked_record_ids(documents: Sequence[Any]) -> list[str]:
    ranked: list[str] = []
    for document in documents:
        record_id = str(document.metadata.get("record_id") or "")
        ranked.append(record_id)
    return ranked


def _unique_relevant_hits(ranked_ids: Sequence[str], relevant: set[str], k: int) -> set[str]:
    found: set[str] = set()
    for record_id in ranked_ids[:k]:
        if record_id in relevant:
            found.add(record_id)
    return found


def _recall_at_k(ranked_ids: Sequence[str], relevant: set[str], k: int) -> float:
    if not relevant:
        return 0.0
    return len(_unique_relevant_hits(ranked_ids, relevant, k)) / float(len(relevant))


def _hit_at_k(ranked_ids: Sequence[str], relevant: set[str], k: int) -> float:
    return 1.0 if _unique_relevant_hits(ranked_ids, relevant, k) else 0.0


def _mrr_at_k(ranked_ids: Sequence[str], relevant: set[str], k: int) -> float:
    for rank, record_id in enumerate(ranked_ids[:k], start=1):
        if record_id in relevant:
            return 1.0 / float(rank)
    return 0.0


def _mean(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / float(len(values))


def _strategy_metrics(
    per_question: Sequence[dict[str, Any]],
) -> dict[str, float]:
    return {
        "recall_at_1": _mean([item["recall_at_1"] for item in per_question]),
        "recall_at_3": _mean([item["recall_at_3"] for item in per_question]),
        "recall_at_5": _mean([item["recall_at_5"] for item in per_question]),
        "hit_rate_at_5": _mean([item["hit_rate_at_5"] for item in per_question]),
        "mrr_at_10": _mean([item["mrr_at_10"] for item in per_question]),
        "question_count": float(len(per_question)),
    }


def _search_ranked(
    store: TenantSqliteVecStore,
    retriever: TenantHybridRetriever,
    query: str,
    strategy: str,
    k: int,
) -> list[Any]:
    if strategy == "vector_only":
        return [document for document, _score in store.similarity_search_with_score(query, k=k)]
    if strategy == "keyword_only":
        return [document for document, _score in store.keyword_search_with_score(query, k=k)]
    if strategy == "hybrid":
        return retriever.hybrid_search(query, k=k)
    raise RuntimeError(f"Unknown retrieval strategy {strategy!r}")


def mode_retrieval_metrics(payload: dict[str, Any]) -> dict[str, Any]:
    root = _repo_root()
    work_root = Path(payload["work_root"])
    work_root.mkdir(parents=True, exist_ok=True)
    questions_path = Path(
        payload.get("questions_path") or (root / "evals" / "rag" / "questions.jsonl")
    )
    petpal_fixture = Path(
        payload.get("petpal_fixture")
        or (root / "app" / "tests" / "fixtures" / "rag" / "retrieval_eval_vectors.json")
    )
    booknook_fixture = Path(
        payload.get("booknook_fixture")
        or (
            root
            / "app"
            / "tests"
            / "fixtures"
            / "rag"
            / "retrieval_eval_booknook_vectors.json"
        )
    )
    k = int(payload.get("k", 10))
    force_python = bool(payload.get("force_python_fallback", True))
    include_near_miss = bool(payload.get("include_near_miss", False))
    metric_types = {"factual_single", "multi_doc", "conflicting_versions"}
    if include_near_miss:
        metric_types.add("near_miss")

    questions = _load_jsonl(questions_path)
    embedder = CountingEmbeddings()
    petpal = TenantSqliteVecStore.from_fixture(
        petpal_fixture,
        embedder,
        db_path=work_root / "retrieval-petpal.sqlite",
        force_python_fallback=force_python,
    )
    booknook = TenantSqliteVecStore.from_fixture(
        booknook_fixture,
        CountingEmbeddings(),
        db_path=work_root / "retrieval-booknook.sqlite",
        force_python_fallback=force_python,
    )
    stores = {"default": petpal, "booknook": booknook}
    retrievers = {
        tenant_id: TenantHybridRetriever(vector_store=store, k=k)
        for tenant_id, store in stores.items()
    }

    strategies = ("vector_only", "keyword_only", "hybrid")
    per_strategy: dict[str, list[dict[str, Any]]] = {name: [] for name in strategies}
    evaluated = 0
    for row in questions:
        qtype = str(row.get("type") or "")
        relevant_ids = [str(item) for item in (row.get("relevant_record_ids") or []) if item]
        if qtype not in metric_types or not relevant_ids:
            continue
        tenant_id = str(row.get("tenant") or "default")
        store = stores.get(tenant_id)
        retriever = retrievers.get(tenant_id)
        if store is None or retriever is None:
            raise RuntimeError(f"No retrieval fixture for tenant {tenant_id!r}")
        relevant = set(relevant_ids)
        query = str(row.get("question") or "")
        evaluated += 1
        for strategy in strategies:
            documents = _search_ranked(store, retriever, query, strategy, k)
            ranked = _ranked_record_ids(documents)
            per_strategy[strategy].append(
                {
                    "id": row.get("id"),
                    "type": qtype,
                    "tenant": tenant_id,
                    "ranked_record_ids": ranked,
                    "recall_at_1": _recall_at_k(ranked, relevant, 1),
                    "recall_at_3": _recall_at_k(ranked, relevant, 3),
                    "recall_at_5": _recall_at_k(ranked, relevant, 5),
                    "hit_rate_at_5": _hit_at_k(ranked, relevant, 5),
                    "mrr_at_10": _mrr_at_k(ranked, relevant, 10),
                }
            )

    isolation_k = k
    booknook_questions = [
        str(row.get("question") or "")
        for row in questions
        if str(row.get("type") or "") == "cross_tenant"
        or (
            str(row.get("tenant") or "") == "booknook"
            and str(row.get("type") or "") == "factual_single"
        )
    ]
    petpal_questions = [
        str(row.get("question") or "")
        for row in questions
        if str(row.get("tenant") or "default") == "default"
        and str(row.get("type") or "") in metric_types
        and (row.get("relevant_record_ids") or [])
    ]

    petpal_foreign: list[dict[str, Any]] = []
    for query in booknook_questions:
        documents = retrievers["default"].hybrid_search(query, k=isolation_k)
        for document in documents:
            tenant = str(document.metadata.get("tenant_id") or "")
            record_id = str(document.metadata.get("record_id") or "")
            text = document.page_content
            if (
                tenant != "default"
                or record_id.startswith("REQ-NOOK")
                or "BookNook" in text
                or "reading-room" in text.lower()
            ):
                petpal_foreign.append(
                    {
                        "query": query,
                        "tenant_id": tenant,
                        "record_id": record_id,
                    }
                )

    booknook_foreign: list[dict[str, Any]] = []
    for query in petpal_questions:
        documents = retrievers["booknook"].hybrid_search(query, k=isolation_k)
        for document in documents:
            tenant = str(document.metadata.get("tenant_id") or "")
            record_id = str(document.metadata.get("record_id") or "")
            text = document.page_content.lower()
            if (
                tenant != "booknook"
                or record_id.startswith(("REQ-BOOK", "TC-", "BUG-"))
                or "grooming" in text
                or "petpal" in text
            ):
                booknook_foreign.append(
                    {
                        "query": query,
                        "tenant_id": tenant,
                        "record_id": record_id,
                    }
                )

    petpal_count = petpal.count()
    booknook_count = booknook.count()
    petpal.close()
    booknook.close()

    metrics = {name: _strategy_metrics(rows) for name, rows in per_strategy.items()}
    return {
        "k": k,
        "question_count": evaluated,
        "metrics": metrics,
        "per_question": per_strategy,
        "isolation": {
            "petpal_foreign_chunks": petpal_foreign,
            "booknook_foreign_chunks": booknook_foreign,
            "foreign_chunk_count": len(petpal_foreign) + len(booknook_foreign),
            "petpal_chunk_count": petpal_count,
            "booknook_chunk_count": booknook_count,
            "booknook_queries_on_petpal": len(booknook_questions),
            "petpal_queries_on_booknook": len(petpal_questions),
        },
    }


def mode_pdf_limits(payload: dict[str, Any]) -> dict[str, Any]:
    from app.src.rag import pdf_extract

    if "max_pdf_bytes" in payload:
        pdf_extract.MAX_PDF_BYTES = int(payload["max_pdf_bytes"])
    if "max_pdf_pages" in payload:
        pdf_extract.MAX_PDF_PAGES = int(payload["max_pdf_pages"])
    if "max_pdf_chars" in payload:
        pdf_extract.MAX_PDF_CHARS = int(payload["max_pdf_chars"])
    path = Path(payload["file"])
    try:
        extraction = pdf_extract.extract_pdf(path)
    except pdf_extract.PdfExtractError as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "page_count": len(extraction.pages),
        "markdown_chars": len(extraction.markdown),
    }


HANDLERS = {
    "content_hash_cache": mode_content_hash_cache,
    "embed_batching": mode_embed_batching,
    "in_call_content_hash_dedupe": mode_in_call_content_hash_dedupe,
    "hybrid_search": mode_hybrid_search,
    "tenant_isolation": mode_tenant_isolation,
    "provider_policy": mode_provider_policy,
    "write_fixtures": mode_write_fixtures,
    "index_via_ingest": mode_index_via_ingest,
    "loader_symlink_reject": mode_loader_symlink_reject,
    "loader_walk_skips_symlinks": mode_loader_walk_skips_symlinks,
    "chunker_limits": mode_chunker_limits,
    "pdf_limits": mode_pdf_limits,
    "retrieval_metrics": mode_retrieval_metrics,
}


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        print(f"offline_harness expected JSON on stdin: {exc}", file=sys.stderr)
        return 1
    mode = payload.get("mode")
    handler = HANDLERS.get(mode)
    if handler is None:
        print(f"unknown mode {mode!r}", file=sys.stderr)
        return 1
    try:
        result = handler(payload)
    except Exception as exc:  # noqa: BLE001 - surface to pytest via stderr
        print(str(exc), file=sys.stderr)
        return 1
    json.dump(result, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
