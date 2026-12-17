"""Ingest one local PDF or Markdown file from ``data/private/``.

ISTQB files (``licensed_reference``) are checked against
``app/rag_manifest/istqb_manifest.json``:

- sha256 matches a row: extract and chunk, and record that row's version.
  When ``sha256Status`` is ``"to verify"``, the summary says so.
- the row's sha256 is null: extract and chunk, print the local sha256, and
  ask for it to be added to the manifest in a pull request.
- no row matches: refuse with a non-zero exit. The file is not read for text.

The owner's own notes (``owner_private``) are chunked without a manifest
entry. Stdout is a JSON summary with chunk metadata and no passage text.
``--jsonl`` writes the chunks under ``data/private/`` for a later index.
``--index`` optionally writes the same chunks into that tenant's
``TenantSqliteVecStore`` (Ollama-only for private licence classes).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Mapping

from app.src.rag.chunker import ChunkMapError, MAX_SOURCE_CHARS, chunk_text
from app.src.rag.loader import LoaderError, read_file_bytes, repo_root as default_repo_root
from app.src.rag.manifest import load_manifest, repo_manifest_path
from app.src.rag.manifest_hash import sha256_file
from app.src.rag.pdf_extract import (
    MAX_PDF_BYTES,
    PdfExtractError,
    chunk_pdf,
)

if TYPE_CHECKING:
    from langchain_core.embeddings import Embeddings

LICENSED = "licensed_reference"
OWNER = "owner_private"
ISTQB_TENANT = "istqb-reference"
OWNER_TENANT = "owner-notes"
COPYRIGHT_HOLDER = "ISTQB"
_TEXT_SUFFIXES = frozenset({".md", ".markdown", ".txt"})
_SLUG = re.compile(r"[^a-z0-9]+")
MAX_TEXT_FILE_BYTES = MAX_SOURCE_CHARS * 4

_MISMATCH = (
    "The file does not match any listed manifest version. "
    "It may be the wrong file, or a newer version that is not in the manifest yet."
)


class IngestError(Exception):
    """A local ingest that must stop without writing chunks."""

    def __init__(self, message: str, payload: dict[str, object] | None = None):
        super().__init__(message)
        self.message = message
        self.payload = payload or {"status": "refused", "message": message}


def ingest_file(
    path: Path,
    *,
    repo_root: Path | None = None,
    manifest_path: Path | None = None,
    licence_class: str | None = None,
    doc_id: str | None = None,
    jsonl_path: Path | None = None,
    index: bool = False,
    embeddings: Embeddings | None = None,
    force_python_fallback: bool = False,
) -> dict[str, object]:
    """Ingest ``path`` and return the JSON summary. Raises ``IngestError`` to refuse.

    When ``index`` is true, chunks are also written into the tenant's
    ``TenantSqliteVecStore``. Pass ``embeddings`` to avoid live model calls
    (tests); otherwise the embedder chain from ``provider_policy`` is used.
    """
    root = (repo_root or default_repo_root()).resolve()
    private = (root / "data" / "private").resolve()
    candidate = path.expanduser()
    if candidate.is_symlink():
        raise IngestError(f"refusing to follow symlink: {path}")
    source = candidate.resolve(strict=False)
    if not _is_inside(source, private):
        raise IngestError(f"{path} is outside data/private/.")
    if source.is_symlink():
        raise IngestError(f"refusing to follow symlink: {path}")
    if not source.is_file():
        raise IngestError(f"file not found: {path}")
    if _path_has_symlink(source, private):
        raise IngestError(f"refusing to follow symlink in path: {path}")

    chosen = _licence_class(source, private, licence_class)
    suffix = source.suffix.lower()
    if chosen == LICENSED and suffix != ".pdf":
        raise IngestError("A licensed_reference file must be a PDF.")
    if chosen == OWNER and suffix != ".pdf" and suffix not in _TEXT_SUFFIXES:
        raise IngestError("An owner_private file must be PDF, Markdown, or text.")

    max_bytes = MAX_PDF_BYTES if suffix == ".pdf" else MAX_TEXT_FILE_BYTES
    size = source.stat().st_size
    if size > max_bytes:
        raise IngestError(
            f"file exceeds size limit of {max_bytes} bytes ({size} bytes): {source}"
        )

    digest = sha256_file(source)
    outcome = "owner"
    message = "Ingested owner notes. licence_class is owner_private, so no manifest entry is required."
    sha_status: str | None = None
    if chosen == LICENSED:
        manifest_file = manifest_path or repo_manifest_path(root)
        data, errors = load_manifest(manifest_file)
        if errors or data is None:
            detail = "; ".join(errors) if errors else "manifest could not be read"
            raise IngestError(f"Manifest check failed: {detail}", _refused(detail, digest, chosen))
        documents = data["documents"]
        if not isinstance(documents, list):
            raise IngestError("Manifest check failed: documents missing", _refused(_MISMATCH, digest, chosen))
        decision = _classify_hash(documents, digest, doc_id)
        if decision[0] == "mismatch":
            raise IngestError(decision[2], _refused(decision[2], digest, chosen))
        outcome, entry, message = decision
        if entry is None:
            raise IngestError(message, _refused(message, digest, chosen))
        metadata = _reference_metadata(entry, digest)
        sha_status = str(entry.get("sha256Status") or "")
    else:
        metadata = _owner_metadata(source, digest)

    destination = _jsonl_destination(jsonl_path, private) if jsonl_path is not None else None
    chunks, page_count = _chunk_source(source, suffix, metadata)
    if destination is not None:
        _write_jsonl(destination, chunks)
    index_info: dict[str, object] | None = None
    if index:
        index_info = _index_chunks(
            chunks,
            tenant_id=str(metadata["tenant_id"]),
            licence_class=str(metadata["licence_class"]),
            repo_root=root,
            embeddings=embeddings,
            force_python_fallback=force_python_fallback,
        )
    return _summary(
        metadata,
        chunks,
        outcome=outcome,
        message=message,
        digest=digest,
        sha_status=sha_status,
        page_count=page_count,
        jsonl=destination,
        index_info=index_info,
    )


def _index_chunks(
    chunks: list,
    *,
    tenant_id: str,
    licence_class: str,
    repo_root: Path,
    embeddings: Embeddings | None,
    force_python_fallback: bool,
) -> dict[str, object]:
    from app.src.rag.embeddings import build_embeddings
    from app.src.rag.tenants import TenantError, ensure_tenant_matches_licence
    from app.src.rag.vector_store import TenantSqliteVecStore

    try:
        spec = ensure_tenant_matches_licence(tenant_id, licence_class)
    except TenantError as exc:
        raise IngestError(str(exc)) from exc
    embedder = embeddings or build_embeddings(licence_class)
    store = TenantSqliteVecStore.for_tenant(
        spec,
        embedder,
        root=repo_root,
        force_python_fallback=force_python_fallback,
    )
    try:
        before_calls = store.embedding_calls
        ids = store.add_documents(chunks)
        return {
            "indexed": True,
            "tenant_id": spec.tenant_id,
            "index_path": str(spec.db_path(repo_root)),
            "chunk_ids": ids,
            "embedding_calls": store.embedding_calls - before_calls,
            "reused_chunks": store.reused_chunks,
            "vector_backend": store.vector_backend,
        }
    finally:
        store.close()


def _licence_class(source: Path, private: Path, explicit: str | None) -> str:
    if explicit in {LICENSED, OWNER}:
        return explicit
    if explicit:
        raise IngestError("licence class must be licensed_reference or owner_private.")
    if _is_inside(source, private / "istqb"):
        return LICENSED
    if _is_inside(source, private / "owner"):
        return OWNER
    raise IngestError(
        "Pass --licence-class, or place ISTQB files in data/private/istqb/ "
        "and your own notes in data/private/owner/."
    )


def _classify_hash(
    documents: list[object],
    digest: str,
    doc_id: str | None,
) -> tuple[str, Mapping[str, object] | None, str]:
    pool = [item for item in documents if isinstance(item, dict)]
    if doc_id is not None:
        pool = [item for item in pool if item.get("id") == doc_id]
        if not pool:
            return "mismatch", None, f"No manifest document has id {doc_id}."
    matches = [item for item in pool if item.get("sha256") == digest]
    if len(matches) == 1:
        return "match", matches[0], _match_message(matches[0])
    if len(matches) > 1:
        return "mismatch", None, "More than one manifest row has this sha256, so the file was not ingested."
    nulls = [item for item in pool if item.get("sha256") is None]
    if len(nulls) == 1:
        return "null", nulls[0], _null_message(nulls[0], digest)
    if len(nulls) > 1:
        return (
            "mismatch",
            None,
            "Manifest sha256 is null for more than one row. Pass --doc-id for the version you downloaded.",
        )
    return "mismatch", None, _MISMATCH


def _match_message(entry: Mapping[str, object]) -> str:
    base = f"sha256 matches the manifest entry {entry.get('id')} {entry.get('versionLabel')}."
    if entry.get("sha256Status") == "to verify":
        return (
            base
            + ' sha256Status is "to verify". Confirm this file on your machine before relying on the hash.'
        )
    return base


def _null_message(entry: Mapping[str, object], digest: str) -> str:
    return (
        f"Manifest sha256 is null for {entry.get('id')} {entry.get('versionLabel')}. "
        f"Local sha256 is {digest}. Add this sha256 to the manifest in a pull request."
    )


def _reference_metadata(entry: Mapping[str, object], digest: str) -> dict[str, str]:
    return {
        "tenant_id": ISTQB_TENANT,
        "doc_id": f"{entry.get('id')}-{entry.get('version')}",
        "source_name": str(entry.get("sourceName") or ""),
        "source_version": str(entry.get("versionLabel") or ""),
        "source_date": str(entry.get("documentDate") or ""),
        "licence_class": LICENSED,
        "copyright_holder": COPYRIGHT_HOLDER,
        "source_file_hash": digest,
    }


def _owner_metadata(path: Path, digest: str) -> dict[str, str]:
    stem = path.stem.strip() or "notes"
    slug = _SLUG.sub("-", stem.lower()).strip("-") or "notes"
    modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).date().isoformat()
    return {
        "tenant_id": OWNER_TENANT,
        "doc_id": f"owner-{slug}"[:80],
        "source_name": stem,
        "source_version": "local",
        "source_date": modified,
        "licence_class": OWNER,
        "copyright_holder": "",
        "source_file_hash": digest,
    }


def _chunk_source(path: Path, suffix: str, metadata: Mapping[str, str]) -> tuple[list, int | None]:
    if suffix == ".pdf":
        try:
            chunks, extraction = chunk_pdf(path, metadata)
        except PdfExtractError as exc:
            raise IngestError(str(exc)) from exc
        return chunks, len(extraction.pages)
    try:
        data = read_file_bytes(path, max_bytes=MAX_TEXT_FILE_BYTES)
        text = data.decode("utf-8")
    except LoaderError as exc:
        raise IngestError(str(exc)) from exc
    except UnicodeError as exc:
        raise IngestError("The file is not valid UTF-8.") from exc
    if not text.strip():
        raise IngestError("The file has no text to ingest.")
    try:
        chunks = chunk_text(text, metadata)
    except (ValueError, ChunkMapError) as exc:
        raise IngestError(str(exc)) from exc
    if not chunks:
        raise IngestError("The file produced no chunks.")
    return chunks, None


def _path_has_symlink(path: Path, root: Path) -> bool:
    """Return True if ``path`` or any ancestor under ``root`` is a symlink."""
    try:
        current = path
        while True:
            if current.is_symlink():
                return True
            if current == root:
                break
            parent = current.parent
            if parent == current:
                break
            current = parent
    except OSError:
        return True
    return False


def _jsonl_destination(path: Path, private: Path) -> Path:
    destination = path.expanduser()
    if not destination.is_absolute():
        destination = Path.cwd() / destination
    destination = destination.resolve()
    if not _is_inside(destination, private):
        raise IngestError("JSONL output must stay under data/private/.")
    return destination


def _write_jsonl(path: Path, chunks: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for chunk in chunks:
            json.dump(
                {"page_content": chunk.page_content, "metadata": chunk.metadata},
                handle,
                ensure_ascii=False,
            )
            handle.write("\n")


def _summary(
    metadata: Mapping[str, str],
    chunks: list,
    *,
    outcome: str,
    message: str,
    digest: str,
    sha_status: str | None,
    page_count: int | None,
    jsonl: Path | None,
    index_info: dict[str, object] | None = None,
) -> dict[str, object]:
    records = [chunk.metadata.get("record_id", "") for chunk in chunks if chunk.metadata.get("record_id")]
    payload: dict[str, object] = {
        "status": "ingested",
        "outcome": outcome,
        "message": message,
        "licence_class": metadata["licence_class"],
        "tenant_id": metadata["tenant_id"],
        "doc_id": metadata["doc_id"],
        "source_name": metadata["source_name"],
        "source_version": metadata["source_version"],
        "source_date": metadata["source_date"],
        "copyright_holder": metadata["copyright_holder"],
        "source_file_hash": digest,
        "local_sha256": digest,
        "sha256_status": sha_status,
        "chunk_count": len(chunks),
        "page_count": page_count,
        "records": records,
        "chunks": [{"metadata": chunk.metadata} for chunk in chunks],
        "jsonl": str(jsonl) if jsonl is not None else None,
        "index": index_info,
    }
    return payload


def _refused(message: str, digest: str, licence_class: str) -> dict[str, object]:
    return {
        "status": "refused",
        "outcome": "mismatch",
        "message": message,
        "licence_class": licence_class,
        "local_sha256": digest,
    }


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.src.rag.ingest_local",
        description=(
            "Ingest a local PDF or Markdown file from data/private/. "
            "ISTQB PDFs are checked against the committed manifest. "
            "Stdout is a JSON summary. Pass --jsonl to write chunks under data/private/."
        ),
    )
    parser.add_argument("file", type=Path, help="PDF or Markdown file inside data/private/")
    parser.add_argument("--repo-root", type=Path, default=None, help="Checkout root. Defaults to this repo.")
    parser.add_argument("--manifest", type=Path, default=None, help="Manifest JSON. Defaults to app/rag_manifest/istqb_manifest.json.")
    parser.add_argument("--licence-class", choices=(LICENSED, OWNER), default=None)
    parser.add_argument("--doc-id", default=None, help="Manifest document id to check, such as ctfl.")
    parser.add_argument("--jsonl", type=Path, default=None, help="Write chunks as JSONL under data/private/.")
    parser.add_argument(
        "--index",
        action="store_true",
        help=(
            "Also write chunks into the tenant SQLite index. "
            "Private tenants use Ollama embeddings only."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the local ingest command."""
    args = _parser().parse_args(argv)
    try:
        payload = ingest_file(
            args.file,
            repo_root=args.repo_root,
            manifest_path=args.manifest,
            licence_class=args.licence_class,
            doc_id=args.doc_id,
            jsonl_path=args.jsonl,
            index=bool(args.index),
        )
    except IngestError as exc:
        print(exc.message, file=sys.stderr)
        json.dump(exc.payload, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
        return 1
    json.dump(payload, sys.stdout, indent=2, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
