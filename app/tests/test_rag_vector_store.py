"""Offline checks for tenant stores, hybrid search, and provider policy.

The import guard forbids this file from importing ``app.src.rag`` or
LangChain. Tests run ``python -m app.src.rag.offline_harness`` instead.
No network and no live model calls.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "app" / "tests" / "fixtures" / "rag"


def _run(payload: dict) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "app.src.rag.offline_harness"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=REPO_ROOT,
        env=env,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_reingest_makes_zero_new_embedding_calls(tmp_path: Path):
    result = _run(
        {
            "mode": "content_hash_cache",
            "db_path": str(tmp_path / "cache.sqlite"),
        }
    )
    assert result["first_document_calls"] == 1
    assert result["first_documents_embedded"] >= 1
    assert result["second_document_calls"] == 0
    assert result["second_documents_embedded"] == 0
    assert result["reused_chunks"] >= len(result["first_ids"])
    assert result["first_ids"] == result["second_ids"]


def test_add_texts_batches_embeddings_over_embed_batch_size(tmp_path: Path):
    # Mirrors EMBED_BATCH_SIZE in vector_store; keep in sync if the constant moves.
    embed_batch_size = 32
    text_count = embed_batch_size + 5
    result = _run(
        {
            "mode": "embed_batching",
            "db_path": str(tmp_path / "batch.sqlite"),
            "embed_batch_size": embed_batch_size,
            "text_count": text_count,
        }
    )
    assert result["text_count"] == text_count
    assert result["ids_len"] == text_count
    assert result["stored_count"] == text_count
    assert result["documents_embedded"] == text_count
    assert result["document_calls"] >= 2
    assert result["max_batch_size"] <= embed_batch_size
    assert all(size <= embed_batch_size for size in result["document_batch_sizes"])
    assert sum(result["document_batch_sizes"]) == text_count
    # Returned ids stay 1:1 with input order (distinct synthetic texts).
    assert len(result["ids"]) == len(set(result["ids"]))


def test_add_texts_dedupes_identical_content_hash_in_one_call(tmp_path: Path):
    result = _run(
        {
            "mode": "in_call_content_hash_dedupe",
            "db_path": str(tmp_path / "dedupe-texts.sqlite"),
            "use_documents": False,
        }
    )
    assert result["error"] is None
    assert result["ids_len"] == result["input_len"] == 3
    assert result["stored_count"] == 2
    assert result["documents_embedded"] == 2
    assert result["document_calls"] == 1
    assert result["ids_align"] is True
    assert result["unique_id_count"] == 2
    assert result["ids"][0] == result["ids"][2]
    assert result["ids"][0] != result["ids"][1]


def test_add_documents_dedupes_identical_content_hash_in_one_call(tmp_path: Path):
    result = _run(
        {
            "mode": "in_call_content_hash_dedupe",
            "db_path": str(tmp_path / "dedupe-docs.sqlite"),
            "use_documents": True,
        }
    )
    assert result["error"] is None
    assert result["ids_len"] == result["input_len"] == 3
    assert result["stored_count"] == 2
    assert result["documents_embedded"] == 2
    assert result["ids_align"] is True
    assert result["unique_id_count"] == 2
    assert result["ids"][0] == result["ids"][2]


def test_hybrid_search_python_fallback_from_fixture(tmp_path: Path):
    fixture = FIXTURES / "petpal_vectors.json"
    assert fixture.is_file()
    result = _run(
        {
            "mode": "hybrid_search",
            "db_path": str(tmp_path / "petpal-python.sqlite"),
            "fixture_path": str(fixture),
            "force_python_fallback": True,
            "query": "grooming cancellation window",
            "k": 3,
        }
    )
    assert result["vector_backend"] == "python"
    assert result["count"] >= 1
    record_ids = {item["record_id"] for item in result["results"]}
    assert "REQ-BOOK-03" in record_ids or "TC-014" in record_ids
    assert all(item["tenant_id"] == "default" for item in result["results"])
    assert all(isinstance(item["score"], (int, float)) for item in result["results"])


def test_hybrid_search_sqlite_vec_from_fixture(tmp_path: Path):
    fixture = FIXTURES / "petpal_vectors.json"
    result = _run(
        {
            "mode": "hybrid_search",
            "db_path": str(tmp_path / "petpal-vec.sqlite"),
            "fixture_path": str(fixture),
            "force_python_fallback": False,
            "query": "grooming cancellation window",
            "k": 3,
        }
    )
    assert result["vector_backend"] in {"sqlite-vec", "python"}
    assert result["count"] >= 1
    assert all(item["tenant_id"] == "default" for item in result["results"])
    top = result["results"][0]
    assert "grooming" in top["text"].lower() or "cancellation" in top["text"].lower()


def test_tenant_isolation_default_vs_booknook(tmp_path: Path):
    result = _run(
        {
            "mode": "tenant_isolation",
            "work_root": str(tmp_path),
        }
    )
    assert result["petpal_count"] >= 1
    assert result["booknook_count"] >= 1
    assert result["petpal_tenants"] == ["default"]
    assert result["booknook_tenants"] == ["booknook"]
    assert result["petpal_foreign_chunks"] == []
    assert result["booknook_foreign_chunks"] == []


def test_provider_policy_private_never_calls_gemini():
    result = _run({"mode": "provider_policy"})
    assert result["gemini_constructed_for_private_build"] == 0
    assert result["gemini_called_for_private"] == 0
    for licence, detail in result["private"].items():
        assert detail["embedder_providers"] == ["ollama"]
        assert detail["chat_providers"] == ["ollama"]
        assert "Gemini" in detail["gemini_assert"] or "ollama" in detail["gemini_assert"].lower()
        assert all(not item.startswith("gemini:") for item in detail["embedder_ids"])
        assert detail["last_embedder_id"].startswith("ollama:")
    assert result["synthetic_embedder_ids"][0].startswith("gemini:")
    assert result["synthetic_embedder_ids"][1].startswith("ollama:")
    assert result["synthetic_fallback_used"] is True
    assert result["synthetic_last_embedder_id"].startswith("ollama:")
    tenants = result["tenants"]
    assert tenants["default"]["licence_class"] == "synthetic"
    assert tenants["booknook"]["licence_class"] == "synthetic"
    assert tenants["istqb-reference"]["licence_class"] == "licensed_reference"
    assert tenants["owner-notes"]["licence_class"] == "owner_private"
    assert tenants["istqb-reference"]["db_relative"].startswith("data/private/index/")
    assert tenants["owner-notes"]["db_relative"].startswith("data/private/index/")
    assert tenants["default"]["db_relative"].startswith("data/index/")


def test_ingest_local_optional_index_reuses_embeddings(tmp_path: Path):
    private = tmp_path / "data" / "private" / "owner"
    private.mkdir(parents=True)
    notes = private / "studio-notes.md"
    notes.write_text(
        "# Owner notes\n\nLocal grooming reminder for the studio calendar.\n",
        encoding="utf-8",
    )
    # Point the tenant registry paths at tmp by using repo_root=tmp_path and
    # creating the expected relative layout via ingest's root parameter.
    # Tenant db paths are root-relative; create matching private index dir.
    (tmp_path / "data" / "private" / "index").mkdir(parents=True, exist_ok=True)
    # Copy minimal app layout so repo_manifest is unused for owner_private.
    result = _run(
        {
            "mode": "index_via_ingest",
            "file": str(notes),
            "repo_root": str(tmp_path),
            "licence_class": "owner_private",
        }
    )
    assert result["tenant_id"] == "owner-notes"
    assert result["chunk_count"] >= 1
    assert result["first_index"]["indexed"] is True
    assert result["first_document_calls"] >= 1
    assert result["second_document_calls"] == 0
    assert result["second_index"]["embedding_calls"] == 0


def test_synthetic_vector_fixtures_are_committed_and_small():
    petpal = FIXTURES / "petpal_vectors.json"
    booknook = FIXTURES / "booknook_vectors.json"
    assert petpal.is_file()
    assert booknook.is_file()
    petpal_data = json.loads(petpal.read_text(encoding="utf-8"))
    booknook_data = json.loads(booknook.read_text(encoding="utf-8"))
    assert petpal_data["tenant_id"] == "default"
    assert booknook_data["tenant_id"] == "booknook"
    assert petpal_data["chunks"]
    assert booknook_data["chunks"]
    for chunk in petpal_data["chunks"] + booknook_data["chunks"]:
        assert "embedding" in chunk
        assert chunk["metadata"]["licence_class"] == "synthetic"
        # Guard against accidental ISTQB text in fixtures.
        text = chunk["page_content"].lower()
        assert "istqb" not in text
        assert "syllabus" not in text
