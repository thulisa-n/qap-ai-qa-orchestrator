"""Offline HTTP ``/rag`` walkthrough and MCP tool checks.

Does not import ``app.src.rag`` (import guard). HTTP uses TestClient against
the FastAPI app with ``QAP_RAG_OFFLINE``. MCP runs through the offline harness.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]
PETPAL_REQUIREMENTS = (
    REPO_ROOT / "app" / "rag_samples" / "petpal" / "requirements.md"
)
AUTH = {"X-API-Key": "rag-http-token"}


def _run_mcp(payload: dict) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.pop("GEMINI_API_KEY", None)
    env.pop("GOOGLE_API_KEY", None)
    proc = subprocess.run(
        [sys.executable, "-m", "app.src.rag.offline_mcp_harness"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=REPO_ROOT,
        env=env,
        check=False,
        timeout=90,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.fixture()
def rag_client(tmp_path, monkeypatch):
    monkeypatch.setenv("API_AUTH_TOKEN", "rag-http-token")
    monkeypatch.setenv("QAP_RAG_OFFLINE", "1")
    monkeypatch.setenv("QAP_RAG_INDEX_ROOT", str(tmp_path / "index"))
    monkeypatch.setenv("QAP_RATE_LIMIT_REQUESTS", "100000")
    from app.src.middleware_limits import reset_rate_limiter_for_tests
    from app.src.settings import get_settings

    get_settings.cache_clear()
    reset_rate_limiter_for_tests()
    from app.src.app import app

    client = TestClient(app)
    yield client
    get_settings.cache_clear()
    reset_rate_limiter_for_tests()


def test_rag_curl_style_walkthrough(rag_client: TestClient):
    text = PETPAL_REQUIREMENTS.read_text(encoding="utf-8")
    ingest = rag_client.post(
        "/rag/documents",
        headers=AUTH,
        json={
            "docId": "petpal-requirements-v2",
            "sourceName": "PetPal Appointments: Requirements v2",
            "sourceVersion": "v2",
            "sourceDate": "2026-11-02",
            "text": text,
            "licenceClass": "synthetic",
            "docType": "requirements",
        },
    )
    assert ingest.status_code == 200, ingest.text
    body = ingest.json()
    assert body["docId"] == "petpal-requirements-v2"
    assert body["chunkCount"] >= 1
    assert body["replaced"] is False
    assert body["tenantId"] == "default"

    listed = rag_client.get("/rag/documents", headers=AUTH)
    assert listed.status_code == 200
    docs = listed.json()["documents"]
    assert any(item["docId"] == "petpal-requirements-v2" for item in docs)
    assert all("text" not in item for item in docs)
    assert all("page_content" not in item for item in docs)

    search = rag_client.post(
        "/rag/search",
        headers=AUTH,
        json={"query": "grooming cancellation window", "topK": 5},
    )
    assert search.status_code == 200, search.text
    search_body = search.json()
    assert search_body["tenantId"] == "default"
    assert search_body["results"]
    assert "embedder" in search_body
    assert isinstance(search_body["bestScore"], (int, float))

    answered = rag_client.post(
        "/rag/query",
        headers=AUTH,
        json={
            "question": "What is the grooming cancellation window for PetPal?",
            "topK": 5,
        },
    )
    assert answered.status_code == 200, answered.text
    answered_body = answered.json()
    assert answered_body["refused"] is False
    assert answered_body["answer"]
    assert answered_body["citations"]
    assert answered_body["refusalReason"] is None

    refused = rag_client.post(
        "/rag/query",
        headers=AUTH,
        json={"question": "Who won the 1998 world cup final?", "topK": 5},
    )
    assert refused.status_code == 200, refused.text
    refused_body = refused.json()
    assert refused_body["refused"] is True
    assert refused_body["refusalReason"] == "no_relevant_sources"
    assert refused_body["answer"] is None
    assert refused_body["citations"] == []

    deleted = rag_client.delete(
        "/rag/documents/petpal-requirements-v2",
        headers=AUTH,
    )
    assert deleted.status_code == 204

    listed_after = rag_client.get("/rag/documents", headers=AUTH)
    assert listed_after.status_code == 200
    assert listed_after.json()["documents"] == []

    missing = rag_client.delete(
        "/rag/documents/petpal-requirements-v2",
        headers=AUTH,
    )
    assert missing.status_code == 404


def test_rag_requires_api_key(rag_client: TestClient):
    missing = rag_client.get("/rag/documents")
    assert missing.status_code == 401

    wrong = rag_client.get("/rag/documents", headers={"X-API-Key": "wrong-key"})
    assert wrong.status_code == 401


def test_rag_invalid_input_returns_422(rag_client: TestClient):
    short = rag_client.post(
        "/rag/search",
        headers=AUTH,
        json={"query": "ab", "topK": 5},
    )
    assert short.status_code == 422

    bad_top = rag_client.post(
        "/rag/search",
        headers=AUTH,
        json={"query": "grooming cancellation", "topK": 99},
    )
    assert bad_top.status_code == 422

    bad_tenant = rag_client.get(
        "/rag/documents",
        headers={**AUTH, "X-Tenant-Id": "../etc"},
    )
    assert bad_tenant.status_code == 422


def test_rag_delete_unknown_or_other_tenant_is_404(rag_client: TestClient, tmp_path):
    text = "# BookNook\n\n### REQ-ROOM-01\n\nBookNook members reserve a chair and a lamp.\n"
    created = rag_client.post(
        "/rag/documents",
        headers={**AUTH, "X-Tenant-Id": "booknook"},
        json={
            "docId": "booknook-requirements-v1",
            "sourceName": "BookNook: Requirements v1",
            "sourceVersion": "v1",
            "sourceDate": "2026-10-20",
            "text": text,
            "licenceClass": "synthetic",
            "docType": "requirements",
        },
    )
    assert created.status_code == 200, created.text

    # Same doc id on the default tenant is not found.
    missing = rag_client.delete(
        "/rag/documents/booknook-requirements-v1",
        headers=AUTH,
    )
    assert missing.status_code == 404

    unknown = rag_client.delete(
        "/rag/documents/does-not-exist",
        headers=AUTH,
    )
    assert unknown.status_code == 404


def test_rag_documents_refuse_private_licence_classes(rag_client: TestClient):
    for licence in ("licensed_reference", "owner_private"):
        response = rag_client.post(
            "/rag/documents",
            headers=AUTH,
            json={
                "docId": "private-should-fail",
                "sourceName": "Should Fail",
                "sourceVersion": "v1",
                "sourceDate": "2026-01-01",
                "text": "Private content must not enter through this API.",
                "licenceClass": licence,
            },
        )
        assert response.status_code == 422, response.text


def test_mcp_tool_lists_and_runs(tmp_path: Path):
    result = _run_mcp(
        {
            "mode": "list_and_search",
            "work_root": str(tmp_path / "mcp-index"),
            "query": "grooming cancellation window",
            "topK": 3,
        }
    )
    assert "qap_search_docs" in result["tool_names"]
    assert "qap_suggest_test_techniques" not in result["tool_names"]
    assert result["call_is_error"] is False
    direct = result["direct"]
    assert direct["tenantId"] == "default"
    assert direct["results"]
    assert "embedder" in direct
    assert isinstance(direct["bestScore"], (int, float))
    assert "belowThreshold" in direct
    first = direct["results"][0]
    for key in (
        "sourceName",
        "sourceVersion",
        "sectionId",
        "sectionTitle",
        "page",
        "recordId",
        "text",
        "score",
    ):
        assert key in first


def test_existing_health_and_jobs_routes_unchanged(rag_client: TestClient):
    from app.src.app import app

    paths = set(app.openapi()["paths"])
    assert "/rag/documents" in paths
    assert "/rag/search" in paths
    assert "/rag/query" in paths
    assert "/rag/techniques" not in paths

    health = rag_client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    jobs = rag_client.get("/jobs", headers=AUTH)
    assert jobs.status_code == 200
