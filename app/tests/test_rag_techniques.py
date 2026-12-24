"""Offline technique-suggestion, HTTP, MCP, and reference_lookup checks.

Does not import ``app.src.rag`` (import guard). Harnesses run in subprocesses
with ``QAP_RAG_OFFLINE`` and NetworkGuard; no live network calls.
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
AUTH = {"X-API-Key": "rag-techniques-token"}
STANDIN_DIR = REPO_ROOT / "app" / "rag_samples" / "reference-standin"


def _run_techniques(payload: dict) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.pop("GEMINI_API_KEY", None)
    env.pop("GOOGLE_API_KEY", None)
    proc = subprocess.run(
        [sys.executable, "-m", "app.src.rag.offline_techniques_harness"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=REPO_ROOT,
        env=env,
        check=False,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "attempted a real network connection" not in proc.stderr
    return json.loads(proc.stdout)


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
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _seed_index_via_harness(tmp_path: Path) -> Path:
    """Seed stand-in into a private index root and return that root."""
    work = tmp_path / "index"
    result = _run_techniques(
        {
            "mode": "covered_target",
            "work_root": str(work),
            "targetType": "booking form with price bands and date limits",
        }
    )
    assert result["seed"]["chunkCount"] >= 1
    return work


@pytest.fixture()
def rag_client(tmp_path, monkeypatch):
    index_root = _seed_index_via_harness(tmp_path)
    monkeypatch.setenv("API_AUTH_TOKEN", "rag-techniques-token")
    monkeypatch.setenv("QAP_RAG_OFFLINE", "1")
    monkeypatch.setenv("QAP_RAG_INDEX_ROOT", str(index_root))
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


def test_standin_corpus_is_original_and_present():
    assert STANDIN_DIR.is_dir()
    files = sorted(path.name for path in STANDIN_DIR.glob("*.md"))
    assert "technique-guide.md" in files
    assert "technique-catalog.md" in files
    # Guard against accidentally committing real syllabus markers.
    banned = ("ISTQB®", "International Software Testing Qualifications Board")
    for path in STANDIN_DIR.glob("*.md"):
        text = path.read_text(encoding="utf-8")
        for token in banned:
            assert token not in text


def test_covered_target_returns_cited_suggestions(tmp_path: Path):
    result = _run_techniques(
        {
            "mode": "covered_target",
            "work_root": str(tmp_path / "covered"),
            "targetType": "booking form with price bands and date limits",
            "details": "Need cases for credit bands and notice windows.",
            "maxSuggestions": 3,
        }
    )
    assert result["network_attempts"] == []
    body = result["result"]
    assert body["refused"] is False
    assert body["refusalReason"] is None
    assert body["suggestions"]
    assert len(body["suggestions"]) <= 3
    for suggestion in body["suggestions"]:
        assert suggestion["technique"]
        assert suggestion["whyRelevant"]
        assert suggestion["citations"]
        for citation in suggestion["citations"]:
            assert citation["sourceName"]
            assert citation["sourceVersion"]
            assert citation["sectionId"]
            assert citation["sectionTitle"]
            assert citation["quote"]
            assert len(citation["quote"]) <= 300
            assert citation.get("page") is not None or citation.get("recordId")


def test_uncovered_target_is_refused(tmp_path: Path):
    result = _run_techniques(
        {
            "mode": "uncovered_target",
            "work_root": str(tmp_path / "uncovered"),
            "targetType": "hardware burn-in for radio firmware",
            "details": "Also marketing copy review for ads",
        }
    )
    assert result["network_attempts"] == []
    body = result["result"]
    assert body["refused"] is True
    assert body["suggestions"] == []
    assert body["refusalReason"] in {
        "no_relevant_sources",
        "model_declined",
        "ungrounded_answer",
    }


def test_forged_citations_are_refused(tmp_path: Path):
    result = _run_techniques(
        {
            "mode": "forged_citations",
            "work_root": str(tmp_path / "forged"),
            "targetType": "booking form with price bands",
        }
    )
    assert result["network_attempts"] == []
    body = result["result"]
    assert body["refused"] is True
    assert body["suggestions"] == []
    assert body["refusalReason"] == "ungrounded_answer"


def test_non_reference_tenant_is_rejected(tmp_path: Path):
    result = _run_techniques(
        {
            "mode": "non_reference_tenant",
            "work_root": str(tmp_path / "nonref"),
            "tenant_id": "default",
        }
    )
    assert result["network_attempts"] == []
    assert result["refused"] is True
    assert result["status_code"] == 422


def test_reference_lookup_interface(tmp_path: Path):
    result = _run_techniques(
        {
            "mode": "reference_lookup",
            "work_root": str(tmp_path / "lookup"),
            "targetType": "booking form with price bands and date limits",
        }
    )
    assert result["network_attempts"] == []
    body = result["result"]
    assert "refused" in body
    assert "suggestions" in body
    assert body["refused"] is False
    assert body["suggestions"]


def test_mcp_suggest_lists_and_runs(tmp_path: Path):
    result = _run_mcp(
        {
            "mode": "list_and_suggest",
            "work_root": str(tmp_path / "mcp-tech"),
            "tenant_id": "istqb-reference",
            "targetType": "booking form with price bands and date limits",
            "maxSuggestions": 3,
        }
    )
    assert "qap_search_docs" in result["tool_names"]
    assert "qap_suggest_test_techniques" in result["tool_names"]
    assert result["call_is_error"] is False
    assert result["tenant_id"] == "istqb-reference"
    direct = result["direct"]
    assert direct["refused"] is False
    assert direct["suggestions"]
    first = direct["suggestions"][0]
    assert "technique" in first
    assert "whyRelevant" in first
    assert first["citations"]
    citation = first["citations"][0]
    for key in ("sourceName", "sourceVersion", "sectionId", "sectionTitle", "quote"):
        assert key in citation


def test_post_techniques_200(rag_client: TestClient):
    response = rag_client.post(
        "/rag/techniques",
        headers={**AUTH, "X-Tenant-Id": "istqb-reference"},
        json={
            "targetType": "booking form with price bands and date limits",
            "details": "Credit bands and notice windows",
            "maxSuggestions": 3,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["refused"] is False
    assert body["suggestions"]
    citation = body["suggestions"][0]["citations"][0]
    assert citation["sourceName"]
    assert citation["sourceVersion"]
    assert citation["quote"]


def test_post_techniques_401(rag_client: TestClient):
    missing = rag_client.post(
        "/rag/techniques",
        json={"targetType": "booking form with price bands"},
    )
    assert missing.status_code == 401

    wrong = rag_client.post(
        "/rag/techniques",
        headers={"X-API-Key": "wrong-key"},
        json={"targetType": "booking form with price bands"},
    )
    assert wrong.status_code == 401


def test_post_techniques_422(rag_client: TestClient):
    short = rag_client.post(
        "/rag/techniques",
        headers={**AUTH, "X-Tenant-Id": "istqb-reference"},
        json={"targetType": "ab"},
    )
    assert short.status_code == 422

    bad_max = rag_client.post(
        "/rag/techniques",
        headers={**AUTH, "X-Tenant-Id": "istqb-reference"},
        json={"targetType": "booking form with price bands", "maxSuggestions": 9},
    )
    assert bad_max.status_code == 422

    # Synthetic tenants are not allowed for technique suggestions.
    non_ref = rag_client.post(
        "/rag/techniques",
        headers=AUTH,
        json={"targetType": "booking form with price bands"},
    )
    assert non_ref.status_code == 422


def test_post_techniques_404_unknown_tenant_shape(rag_client: TestClient):
    # Unknown tenant ids fail validation (422). A missing technique resource
    # is not a separate collection, so use an invalid path for 404.
    missing_route = rag_client.post(
        "/rag/techniques/does-not-exist",
        headers={**AUTH, "X-Tenant-Id": "istqb-reference"},
        json={"targetType": "booking form with price bands"},
    )
    assert missing_route.status_code == 404


def test_technique_prompt_rejects_empty_quotes(tmp_path: Path):
    result = _run_techniques(
        {
            "mode": "prompt_instructions",
            "work_root": str(tmp_path / "tech-prompt"),
            "maxSuggestions": 3,
        }
    )
    assert result["network_attempts"] == []
    prompt = result["prompt"]
    assert 'empty "quote"' in prompt
    assert "non-empty verbatim quote" in prompt
    assert "Return at most 3 suggestions" in prompt
