#!/usr/bin/env python3
"""PetPal RAG demo: cited answer + out-of-scope refusal on a clean clone.

Default path is offline (``QAP_RAG_OFFLINE=1``) using committed synthetic PetPal
docs and the deterministic embedder/chat stubs. With ``QAP_RAG_OFFLINE`` unset
and Gemini or Ollama configured, the same script exercises the live providers
for the synthetic tenant.

Usage (from the repo root):

    pip install -r app/requirements.txt -r app/requirements-rag.txt
    export API_AUTH_TOKEN=demo-token   # only needed if you also hit HTTP
    PYTHONPATH=. QAP_RAG_OFFLINE=1 python scripts/rag_petpal_demo.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PETPAL_DIR = REPO_ROOT / "app" / "rag_samples" / "petpal"


def _ensure_path() -> None:
    root = str(REPO_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)


def main() -> int:
    _ensure_path()
    offline = (os.getenv("QAP_RAG_OFFLINE") or "").strip().lower() in {"1", "true", "yes"}
    if not offline and not (
        os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or os.getenv("OLLAMA_HOST")
    ):
        # Stay useful on a fresh clone with no keys.
        os.environ["QAP_RAG_OFFLINE"] = "1"
        offline = True
        print("No Gemini/Ollama config detected; running with QAP_RAG_OFFLINE=1.\n")

    index_root = Path(tempfile.mkdtemp(prefix="qap-rag-demo-"))
    os.environ["QAP_RAG_INDEX_ROOT"] = str(index_root)

    from app.src.rag.schemas import DocumentIngestRequest
    from app.src.rag.service import ingest_document, query_documents

    requirements = (PETPAL_DIR / "requirements.md").read_text(encoding="utf-8")
    ingest_document(
        DocumentIngestRequest(
            docId="petpal-requirements-v2",
            sourceName="PetPal Appointments: Requirements v2",
            sourceVersion="v2",
            sourceDate="2026-11-02",
            text=requirements,
            licenceClass="synthetic",
            docType="requirements",
        ),
        tenant_id="default",
    )

    answered = query_documents(
        "What is the grooming cancellation window for PetPal?",
        tenant_id="default",
        top_k=5,
    )
    refused = query_documents(
        "Who won the 1998 world cup final?",
        tenant_id="default",
        top_k=5,
    )

    print("=== Cited PetPal answer ===")
    print(json.dumps(answered, indent=2))
    print()
    print("=== Out-of-scope refusal ===")
    print(json.dumps(refused, indent=2))
    print()
    print(f"Mode: {'offline' if offline else 'live-providers'}")
    print(f"Index (ephemeral): {index_root}")

    if answered.get("refused") or not answered.get("citations"):
        print("Expected a cited answer for the cancellation-window question.", file=sys.stderr)
        return 1
    if not refused.get("refused"):
        print("Expected a refusal for the out-of-scope question.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
