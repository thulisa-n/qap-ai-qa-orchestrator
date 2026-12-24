"""Per-tenant SQLite vector store with FTS5 and sqlite-vec.

``TenantSqliteVecStore`` is bound to exactly one tenant SQLite file at
construction. Read and write methods take no tenant argument, so a store
cannot be pointed at another tenant's index.
"""

from __future__ import annotations

import json
import math
import sqlite3
import struct
from pathlib import Path
from typing import Any, Iterable, Sequence

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.vectorstores import VectorStore

from app.src.rag.provider_policy import primary_embedder_id
from app.src.rag.tenants import TenantSpec, get_tenant

METADATA_FIELDS = (
    "tenant_id",
    "doc_id",
    "source_name",
    "source_version",
    "source_date",
    "section_id",
    "section_title",
    "heading_path",
    "page",
    "record_id",
    "licence_class",
    "copyright_holder",
    "source_file_hash",
    "char_start",
    "char_end",
    "content_hash",
)

# Bound embed_documents HTTP payloads for local Ollama (avoids tokenize EOF on large PDFs).
EMBED_BATCH_SIZE = 32

_CREATE_CHUNKS = """
CREATE TABLE IF NOT EXISTS chunks (
    rowid INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    tenant_id TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_version TEXT NOT NULL,
    source_date TEXT NOT NULL,
    section_id TEXT NOT NULL DEFAULT '',
    section_title TEXT NOT NULL DEFAULT '',
    heading_path TEXT NOT NULL DEFAULT '',
    page TEXT NOT NULL DEFAULT '',
    record_id TEXT NOT NULL DEFAULT '',
    licence_class TEXT NOT NULL,
    copyright_holder TEXT NOT NULL DEFAULT '',
    source_file_hash TEXT NOT NULL,
    char_start INTEGER NOT NULL DEFAULT 0,
    char_end INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT NOT NULL UNIQUE,
    page_content TEXT NOT NULL,
    embedding BLOB NOT NULL,
    embedder_id TEXT NOT NULL,
    dim INTEGER NOT NULL
)
"""

_CREATE_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    page_content,
    content='chunks',
    content_rowid='rowid'
)
"""

_FTS_TRIGGERS = (
    """
    CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
      INSERT INTO chunks_fts(rowid, page_content) VALUES (new.rowid, new.page_content);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
      INSERT INTO chunks_fts(chunks_fts, rowid, page_content)
        VALUES('delete', old.rowid, old.page_content);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
      INSERT INTO chunks_fts(chunks_fts, rowid, page_content)
        VALUES('delete', old.rowid, old.page_content);
      INSERT INTO chunks_fts(rowid, page_content) VALUES (new.rowid, new.page_content);
    END
    """,
)

_CREATE_META = """
CREATE TABLE IF NOT EXISTS store_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""

_CREATE_DOCUMENTS = """
CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    source_name TEXT NOT NULL,
    source_version TEXT NOT NULL,
    source_date TEXT NOT NULL,
    licence_class TEXT NOT NULL,
    doc_type TEXT NOT NULL DEFAULT '',
    source_file_hash TEXT NOT NULL DEFAULT '',
    chunk_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
)
"""


def _pack_embedding(values: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(values)}f", *[float(item) for item in values])


def _unpack_embedding(blob: bytes) -> list[float]:
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob))


def _cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    dot = 0.0
    left_norm = 0.0
    right_norm = 0.0
    for a, b in zip(left, right, strict=True):
        dot += a * b
        left_norm += a * a
        right_norm += b * b
    if left_norm <= 0.0 or right_norm <= 0.0:
        return 0.0
    return dot / math.sqrt(left_norm * right_norm)


def _try_load_sqlite_vec(connection: sqlite3.Connection) -> bool:
    try:
        import sqlite_vec
    except ImportError:
        return False
    try:
        connection.enable_load_extension(True)
        sqlite_vec.load(connection)
        connection.enable_load_extension(False)
        return True
    except (AttributeError, sqlite3.Error, OSError):
        try:
            connection.enable_load_extension(False)
        except (AttributeError, sqlite3.Error):
            pass
        return False


class TenantSqliteVecStore(VectorStore):
    """Custom LangChain vector store for exactly one tenant SQLite file."""

    def __init__(
        self,
        db_path: Path | str,
        embedding: Embeddings,
        *,
        tenant_id: str,
        licence_class: str | None = None,
        force_python_fallback: bool = False,
        embedder_id: str | None = None,
    ):
        self.db_path = Path(db_path).expanduser().resolve()
        self.embedding = embedding
        self.tenant_id = tenant_id
        if licence_class is None:
            licence_class = get_tenant(tenant_id).licence_class
        self.licence_class = licence_class
        self.embedder_id = embedder_id or primary_embedder_id(licence_class)
        self.force_python_fallback = force_python_fallback
        self.embedding_calls = 0
        self.reused_chunks = 0
        self.vector_backend = "python"
        self._dim: int | None = None

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._sqlite_vec_loaded = False
        if not force_python_fallback:
            self._sqlite_vec_loaded = _try_load_sqlite_vec(self._conn)
        self._init_schema()
        self._restore_meta()

    @classmethod
    def for_tenant(
        cls,
        tenant: TenantSpec | str,
        embedding: Embeddings,
        *,
        root: Path | None = None,
        force_python_fallback: bool = False,
        embedder_id: str | None = None,
    ) -> TenantSqliteVecStore:
        """Open the store for a registered tenant."""
        spec = get_tenant(tenant) if isinstance(tenant, str) else tenant
        return cls(
            spec.db_path(root),
            embedding,
            tenant_id=spec.tenant_id,
            licence_class=spec.licence_class,
            force_python_fallback=force_python_fallback,
            embedder_id=embedder_id,
        )

    @property
    def embeddings(self) -> Embeddings:
        return self.embedding

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> TenantSqliteVecStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _init_schema(self) -> None:
        self._conn.execute(_CREATE_META)
        self._conn.execute(_CREATE_CHUNKS)
        self._conn.execute(_CREATE_DOCUMENTS)
        self._conn.execute(_CREATE_FTS)
        for statement in _FTS_TRIGGERS:
            self._conn.execute(statement)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_doc_id ON chunks(doc_id)"
        )
        self._conn.commit()

    def _restore_meta(self) -> None:
        rows = {
            row["key"]: row["value"]
            for row in self._conn.execute("SELECT key, value FROM store_meta")
        }
        stored_tenant = rows.get("tenant_id")
        if stored_tenant and stored_tenant != self.tenant_id:
            raise ValueError(
                f"SQLite file {self.db_path} belongs to tenant {stored_tenant!r}, "
                f"not {self.tenant_id!r}."
            )
        if "embedding_dim" in rows:
            self._dim = int(rows["embedding_dim"])
        if self._dim is not None and self._sqlite_vec_loaded:
            self._ensure_vec_table(self._dim)
            self.vector_backend = "sqlite-vec"
        elif self._dim is not None:
            self.vector_backend = "python"
        self._set_meta("tenant_id", self.tenant_id)
        self._set_meta("licence_class", self.licence_class)
        self._set_meta("embedder_id", self.embedder_id)

    def _set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO store_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self._conn.commit()

    def _ensure_vec_table(self, dim: int) -> None:
        if not self._sqlite_vec_loaded:
            return
        existing = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'chunk_vec'"
        ).fetchone()
        if existing:
            self.vector_backend = "sqlite-vec"
            return
        self._conn.execute(
            f"CREATE VIRTUAL TABLE chunk_vec USING vec0("
            f"embedding float[{dim}] distance_metric=cosine"
            f")"
        )
        self._conn.commit()
        self.vector_backend = "sqlite-vec"

    def _set_dim(self, dim: int) -> None:
        if self._dim is None:
            self._dim = dim
            self._set_meta("embedding_dim", str(dim))
            if self._sqlite_vec_loaded:
                self._ensure_vec_table(dim)
            else:
                self.vector_backend = "python"
            return
        if self._dim != dim:
            raise ValueError(
                f"Embedding dimension {dim} does not match store dimension {self._dim}."
            )

    def add_texts(
        self,
        texts: Iterable[str],
        metadatas: list[dict[str, Any]] | None = None,
        *,
        ids: list[str] | None = None,
        embeddings: list[list[float]] | None = None,
        embed_batch_size: int | None = None,
        **kwargs: Any,
    ) -> list[str]:
        """Embed and store texts, reusing rows whose ``content_hash`` already exists.

        Identical ``content_hash`` values within the same call are embedded and
        inserted once; every input position still receives a matching id in the
        returned list. Fresh embeddings are requested in batches of at most
        ``embed_batch_size`` (default ``EMBED_BATCH_SIZE``).
        """
        text_list = list(texts)
        meta_list = list(metadatas) if metadatas is not None else [{} for _ in text_list]
        if len(meta_list) != len(text_list):
            raise ValueError("metadatas length must match texts length.")
        id_list = list(ids) if ids is not None else [None] * len(text_list)
        if len(id_list) != len(text_list):
            raise ValueError("ids length must match texts length.")
        if embeddings is not None and len(embeddings) != len(text_list):
            raise ValueError("embeddings length must match texts length.")
        batch_size = EMBED_BATCH_SIZE if embed_batch_size is None else int(embed_batch_size)
        if batch_size < 1:
            raise ValueError("embed_batch_size must be >= 1.")

        pending_index: list[int] = []
        pending_texts: list[str] = []
        result_ids: list[str | None] = [None] * len(text_list)
        # content_hash -> chunk id for rows already seen in this call (or DB).
        seen_in_call: dict[str, str] = {}

        for index, (text, meta, given_id) in enumerate(
            zip(text_list, meta_list, id_list, strict=True)
        ):
            prepared = self._prepare_metadata(meta, text)
            content_hash = prepared["content_hash"]
            chunk_id = given_id or content_hash
            existing = self._conn.execute(
                "SELECT id FROM chunks WHERE content_hash = ?",
                (content_hash,),
            ).fetchone()
            if existing is not None:
                self.reused_chunks += 1
                reused_id = existing["id"]
                result_ids[index] = reused_id
                seen_in_call[content_hash] = reused_id
                continue
            prior = seen_in_call.get(content_hash)
            if prior is not None:
                self.reused_chunks += 1
                result_ids[index] = prior
                continue
            pending_index.append(index)
            pending_texts.append(text)
            result_ids[index] = chunk_id
            seen_in_call[content_hash] = chunk_id

        vectors: list[list[float] | None] = [None] * len(text_list)
        if embeddings is not None:
            for index in pending_index:
                vectors[index] = embeddings[index]
        elif pending_texts:
            computed: list[list[float]] = []
            for start in range(0, len(pending_texts), batch_size):
                batch = pending_texts[start : start + batch_size]
                computed.extend(self.embedding.embed_documents(batch))
                self.embedding_calls += 1
            if hasattr(self.embedding, "call_count"):
                # FallbackEmbeddings already increments; counting Embeddings track too.
                pass
            for offset, index in enumerate(pending_index):
                vectors[index] = computed[offset]

        for index in pending_index:
            text = text_list[index]
            prepared = self._prepare_metadata(meta_list[index], text)
            chunk_id = result_ids[index]
            if chunk_id is None:
                raise RuntimeError(f"Missing chunk id for pending index {index}.")
            vector = vectors[index]
            if vector is None:
                raise RuntimeError(f"Missing embedding for chunk {chunk_id}.")
            self._insert_chunk(chunk_id, text, prepared, vector)

        self._conn.commit()
        return [chunk_id for chunk_id in result_ids if chunk_id is not None]

    def add_documents(self, documents: list[Document], **kwargs: Any) -> list[str]:
        texts = [document.page_content for document in documents]
        metadatas = [dict(document.metadata) for document in documents]
        ids = kwargs.get("ids")
        if ids is None:
            ids = [document.id for document in documents if document.id]
            if len(ids) != len(documents):
                ids = None
        return self.add_texts(
            texts,
            metadatas,
            ids=ids,
            embeddings=kwargs.get("embeddings"),
            embed_batch_size=kwargs.get("embed_batch_size"),
        )

    def _prepare_metadata(self, metadata: dict[str, Any], text: str) -> dict[str, Any]:
        prepared = {field: metadata.get(field, "") for field in METADATA_FIELDS}
        prepared["tenant_id"] = self.tenant_id
        prepared["licence_class"] = prepared["licence_class"] or self.licence_class
        if prepared["licence_class"] != self.licence_class:
            raise ValueError(
                f"Chunk licence_class {prepared['licence_class']!r} does not match "
                f"store licence_class {self.licence_class!r}."
            )
        if not prepared["content_hash"]:
            import hashlib

            prepared["content_hash"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        for key in ("char_start", "char_end"):
            value = prepared.get(key, 0)
            prepared[key] = int(value) if value not in ("", None) else 0
        for key in METADATA_FIELDS:
            if key in {"char_start", "char_end"}:
                continue
            prepared[key] = "" if prepared[key] is None else str(prepared[key])
        return prepared

    def _insert_chunk(
        self,
        chunk_id: str,
        text: str,
        metadata: dict[str, Any],
        embedding: Sequence[float],
    ) -> None:
        dim = len(embedding)
        self._set_dim(dim)
        blob = _pack_embedding(embedding)
        cursor = self._conn.execute(
            """
            INSERT INTO chunks (
                id, tenant_id, doc_id, source_name, source_version, source_date,
                section_id, section_title, heading_path, page, record_id,
                licence_class, copyright_holder, source_file_hash,
                char_start, char_end, content_hash, page_content,
                embedding, embedder_id, dim
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                chunk_id,
                metadata["tenant_id"],
                metadata["doc_id"],
                metadata["source_name"],
                metadata["source_version"],
                metadata["source_date"],
                metadata["section_id"],
                metadata["section_title"],
                metadata["heading_path"],
                metadata["page"],
                metadata["record_id"],
                metadata["licence_class"],
                metadata["copyright_holder"],
                metadata["source_file_hash"],
                metadata["char_start"],
                metadata["char_end"],
                metadata["content_hash"],
                text,
                blob,
                self.embedder_id,
                dim,
            ),
        )
        rowid = cursor.lastrowid
        if self.vector_backend == "sqlite-vec" and self._sqlite_vec_loaded:
            try:
                self._conn.execute(
                    "INSERT INTO chunk_vec(rowid, embedding) VALUES (?, ?)",
                    (rowid, blob),
                )
            except sqlite3.Error:
                # Keep the chunk row; fall back to Python search for this store.
                self.vector_backend = "python"

    def similarity_search(
        self, query: str, k: int = 4, **kwargs: Any
    ) -> list[Document]:
        return [document for document, _score in self.similarity_search_with_score(query, k=k)]

    def similarity_search_with_score(
        self, query: str, k: int = 4, **kwargs: Any
    ) -> list[tuple[Document, float]]:
        vector = kwargs.get("query_embedding")
        if vector is None:
            vector = self.embedding.embed_query(query)
            self.embedding_calls += 1
        return self.similarity_search_by_vector_with_score(vector, k=k)

    def similarity_search_by_vector(
        self, embedding: list[float], k: int = 4, **kwargs: Any
    ) -> list[Document]:
        return [
            document
            for document, _score in self.similarity_search_by_vector_with_score(
                embedding, k=k
            )
        ]

    def similarity_search_by_vector_with_score(
        self, embedding: Sequence[float], k: int = 4
    ) -> list[tuple[Document, float]]:
        if k <= 0:
            return []
        if self.vector_backend == "sqlite-vec" and self._sqlite_vec_loaded:
            try:
                return self._vec_search(embedding, k)
            except sqlite3.Error:
                self.vector_backend = "python"
        return self._python_search(embedding, k)

    def _vec_search(
        self, embedding: Sequence[float], k: int
    ) -> list[tuple[Document, float]]:
        blob = _pack_embedding(embedding)
        rows = self._conn.execute(
            """
            SELECT chunks.*, chunk_vec.distance AS distance
            FROM chunk_vec
            JOIN chunks ON chunks.rowid = chunk_vec.rowid
            WHERE chunk_vec.embedding MATCH ?
              AND k = ?
            ORDER BY distance
            """,
            (blob, k),
        ).fetchall()
        results: list[tuple[Document, float]] = []
        for row in rows:
            distance = float(row["distance"])
            # Cosine distance from sqlite-vec: lower is better.
            score = max(0.0, 1.0 - distance)
            results.append((self._row_to_document(row, score), score))
        return results

    def _python_search(
        self, embedding: Sequence[float], k: int
    ) -> list[tuple[Document, float]]:
        rows = self._conn.execute("SELECT * FROM chunks").fetchall()
        scored: list[tuple[Document, float]] = []
        for row in rows:
            vector = _unpack_embedding(row["embedding"])
            score = _cosine_similarity(embedding, vector)
            scored.append((self._row_to_document(row, score), score))
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:k]

    def keyword_search_with_score(
        self, query: str, k: int = 4
    ) -> list[tuple[Document, float]]:
        """FTS5 keyword search over this tenant's chunks only."""
        if k <= 0:
            return []
        fts_query = self._fts_query(query)
        if fts_query is None:
            return []
        rows = self._conn.execute(
            """
            SELECT chunks.*, bm25(chunks_fts) AS rank
            FROM chunks_fts
            JOIN chunks ON chunks.rowid = chunks_fts.rowid
            WHERE chunks_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (fts_query, k),
        ).fetchall()
        results: list[tuple[Document, float]] = []
        for index, row in enumerate(rows, start=1):
            # Prefer stable rank-based scores; bm25 sign varies across SQLite builds.
            score = 1.0 / index
            results.append((self._row_to_document(row, score), score))
        return results

    @staticmethod
    def _fts_query(query: str) -> str | None:
        import re

        tokens = re.findall(r"[A-Za-z0-9_-]+", query)
        if not tokens:
            return None
        return " OR ".join(f'"{token}"' for token in tokens)

    def _row_to_document(self, row: sqlite3.Row, score: float | None = None) -> Document:
        metadata = {field: row[field] for field in METADATA_FIELDS}
        metadata["id"] = row["id"]
        metadata["embedder_id"] = row["embedder_id"]
        if score is not None:
            metadata["score"] = score
        return Document(page_content=row["page_content"], metadata=metadata, id=row["id"])

    def get_by_ids(self, ids: Sequence[str]) -> list[Document]:
        documents: list[Document] = []
        for chunk_id in ids:
            row = self._conn.execute(
                "SELECT * FROM chunks WHERE id = ?", (chunk_id,)
            ).fetchone()
            if row is not None:
                documents.append(self._row_to_document(row))
        return documents

    def count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS n FROM chunks").fetchone()
        return int(row["n"])

    def list_documents(self) -> list[dict[str, Any]]:
        """Return document metadata only (no chunk text)."""
        rows = self._conn.execute(
            """
            SELECT doc_id, source_name, source_version, source_date,
                   licence_class, doc_type, source_file_hash, chunk_count, updated_at
            FROM documents
            ORDER BY doc_id
            """
        ).fetchall()
        return [
            {
                "docId": row["doc_id"],
                "sourceName": row["source_name"],
                "sourceVersion": row["source_version"],
                "sourceDate": row["source_date"],
                "licenceClass": row["licence_class"],
                "docType": row["doc_type"] or None,
                "sourceFileHash": row["source_file_hash"] or None,
                "chunkCount": int(row["chunk_count"]),
                "updatedAt": row["updated_at"],
            }
            for row in rows
        ]

    def get_document(self, doc_id: str) -> dict[str, Any] | None:
        """Return one document metadata row, or ``None`` when missing."""
        row = self._conn.execute(
            """
            SELECT doc_id, source_name, source_version, source_date,
                   licence_class, doc_type, source_file_hash, chunk_count, updated_at
            FROM documents
            WHERE doc_id = ?
            """,
            (doc_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "docId": row["doc_id"],
            "sourceName": row["source_name"],
            "sourceVersion": row["source_version"],
            "sourceDate": row["source_date"],
            "licenceClass": row["licence_class"],
            "docType": row["doc_type"] or None,
            "sourceFileHash": row["source_file_hash"] or None,
            "chunkCount": int(row["chunk_count"]),
            "updatedAt": row["updated_at"],
        }

    def document_ids_for_types(self, doc_types: Sequence[str]) -> set[str]:
        """Return doc ids whose ``doc_type`` is in ``doc_types`` (case-sensitive)."""
        wanted = {item for item in doc_types if item}
        if not wanted:
            return set()
        rows = self._conn.execute("SELECT doc_id, doc_type FROM documents").fetchall()
        return {
            str(row["doc_id"])
            for row in rows
            if str(row["doc_type"] or "") in wanted
        }

    def upsert_document_registry(
        self,
        *,
        doc_id: str,
        source_name: str,
        source_version: str,
        source_date: str,
        licence_class: str,
        doc_type: str = "",
        source_file_hash: str = "",
        chunk_count: int = 0,
        updated_at: str,
    ) -> None:
        """Insert or replace the documents-registry row for ``doc_id``."""
        self._conn.execute(
            """
            INSERT INTO documents (
                doc_id, source_name, source_version, source_date,
                licence_class, doc_type, source_file_hash, chunk_count, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_id) DO UPDATE SET
                source_name = excluded.source_name,
                source_version = excluded.source_version,
                source_date = excluded.source_date,
                licence_class = excluded.licence_class,
                doc_type = excluded.doc_type,
                source_file_hash = excluded.source_file_hash,
                chunk_count = excluded.chunk_count,
                updated_at = excluded.updated_at
            """,
            (
                doc_id,
                source_name,
                source_version,
                source_date,
                licence_class,
                doc_type or "",
                source_file_hash or "",
                int(chunk_count),
                updated_at,
            ),
        )
        self._conn.commit()

    def delete_document(self, doc_id: str) -> bool:
        """Delete a document registry row and every chunk derived from it.

        Returns ``True`` when something was removed, ``False`` when the doc
        id was unknown in this tenant store.
        """
        chunk_rows = self._conn.execute(
            "SELECT id, rowid FROM chunks WHERE doc_id = ?",
            (doc_id,),
        ).fetchall()
        registry = self._conn.execute(
            "SELECT doc_id FROM documents WHERE doc_id = ?",
            (doc_id,),
        ).fetchone()
        if not chunk_rows and registry is None:
            return False
        for row in chunk_rows:
            if self.vector_backend == "sqlite-vec":
                try:
                    self._conn.execute(
                        "DELETE FROM chunk_vec WHERE rowid = ?",
                        (row["rowid"],),
                    )
                except sqlite3.Error:
                    pass
            self._conn.execute("DELETE FROM chunks WHERE id = ?", (row["id"],))
        self._conn.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
        self._conn.commit()
        return True

    def delete(self, ids: list[str] | None = None, **kwargs: Any) -> bool | None:
        if ids is None:
            if self.vector_backend == "sqlite-vec":
                try:
                    self._conn.execute("DELETE FROM chunk_vec")
                except sqlite3.Error:
                    pass
            self._conn.execute("DELETE FROM chunks")
            self._conn.commit()
            return True
        for chunk_id in ids:
            row = self._conn.execute(
                "SELECT rowid FROM chunks WHERE id = ?", (chunk_id,)
            ).fetchone()
            if row is None:
                continue
            if self.vector_backend == "sqlite-vec":
                try:
                    self._conn.execute(
                        "DELETE FROM chunk_vec WHERE rowid = ?", (row["rowid"],)
                    )
                except sqlite3.Error:
                    pass
            self._conn.execute("DELETE FROM chunks WHERE id = ?", (chunk_id,))
        self._conn.commit()
        return True

    @classmethod
    def from_texts(
        cls: type[TenantSqliteVecStore],
        texts: list[str],
        embedding: Embeddings,
        metadatas: list[dict[str, Any]] | None = None,
        *,
        ids: list[str] | None = None,
        db_path: Path | str | None = None,
        tenant_id: str | None = None,
        licence_class: str | None = None,
        force_python_fallback: bool = False,
        embeddings: list[list[float]] | None = None,
        **kwargs: Any,
    ) -> TenantSqliteVecStore:
        if db_path is None or tenant_id is None:
            raise ValueError("from_texts requires db_path and tenant_id.")
        store = cls(
            db_path,
            embedding,
            tenant_id=tenant_id,
            licence_class=licence_class,
            force_python_fallback=force_python_fallback,
            embedder_id=kwargs.get("embedder_id"),
        )
        store.add_texts(texts, metadatas, ids=ids, embeddings=embeddings)
        return store

    def export_fixture(self) -> dict[str, Any]:
        """Export chunks and vectors for offline tests (synthetic content only)."""
        rows = self._conn.execute("SELECT * FROM chunks ORDER BY rowid").fetchall()
        chunks = []
        for row in rows:
            chunks.append(
                {
                    "id": row["id"],
                    "page_content": row["page_content"],
                    "metadata": {field: row[field] for field in METADATA_FIELDS},
                    "embedding": _unpack_embedding(row["embedding"]),
                }
            )
        return {
            "tenant_id": self.tenant_id,
            "licence_class": self.licence_class,
            "embedder_id": self.embedder_id,
            "vector_backend": self.vector_backend,
            "chunks": chunks,
        }

    @classmethod
    def from_fixture(
        cls,
        fixture: dict[str, Any] | Path | str,
        embedding: Embeddings,
        *,
        db_path: Path | str,
        force_python_fallback: bool = False,
    ) -> TenantSqliteVecStore:
        """Load a synthetic vector fixture without calling an embedder."""
        if isinstance(fixture, (str, Path)):
            payload = json.loads(Path(fixture).read_text(encoding="utf-8"))
        else:
            payload = fixture
        store = cls(
            db_path,
            embedding,
            tenant_id=str(payload["tenant_id"]),
            licence_class=str(payload.get("licence_class") or "synthetic"),
            force_python_fallback=force_python_fallback,
            embedder_id=str(payload.get("embedder_id") or "fixture:synthetic"),
        )
        texts = [item["page_content"] for item in payload["chunks"]]
        metadatas = [dict(item["metadata"]) for item in payload["chunks"]]
        ids = [item.get("id") for item in payload["chunks"]]
        vectors = [list(item["embedding"]) for item in payload["chunks"]]
        store.add_texts(texts, metadatas, ids=ids, embeddings=vectors)
        return store
