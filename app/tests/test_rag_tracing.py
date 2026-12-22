"""Offline checks for optional Langfuse tracing.

The import guard forbids this file from importing ``app.src.rag`` or
LangChain. Tests run ``python -m app.src.rag.offline_tracing_harness``.
No live Langfuse project is contacted.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run(payload: dict, extra_env: dict[str, str] | None = None) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.pop("GEMINI_API_KEY", None)
    env.pop("GOOGLE_API_KEY", None)
    env.pop("LANGFUSE_PUBLIC_KEY", None)
    env.pop("LANGFUSE_SECRET_KEY", None)
    env.pop("LANGFUSE_HOST", None)
    env.pop("LANGFUSE_BASE_URL", None)
    env.pop("RAG_TRACE_PRIVATE_CONTENT", None)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, "-m", "app.src.rag.offline_tracing_harness"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=REPO_ROOT,
        env=env,
        check=False,
        timeout=90,
    )
    assert proc.returncode == 0, proc.stderr
    assert "attempted a real network connection" not in proc.stderr
    return json.loads(proc.stdout)


def _assert_happy_answer(body: dict) -> None:
    assert body["refused"] is False
    assert body["answer"]
    assert body["citations"]
    assert body["provider"]["name"] == "gemini"
    assert body["provider"]["fallbackUsed"] is False
    assert body["retrieval"]["embedder"] == "fixture:counting"


def test_tracing_off_when_env_unset_matches_baseline(tmp_path: Path):
    result = _run({"mode": "env_unset", "work_root": str(tmp_path)})
    assert result["network_attempts"] == []
    assert result["tracing_enabled"] is False
    assert result["tracing_enabled_before"] is False
    assert result["tracer_is_none"] is True
    assert result["client_created"] is False
    _assert_happy_answer(result["result"])


def test_unreachable_langfuse_host_does_not_break_query(tmp_path: Path):
    result = _run({"mode": "unreachable_host", "work_root": str(tmp_path)})
    assert result["error"] is None
    assert result["network_attempts"] == []
    _assert_happy_answer(result["result"])
    _assert_happy_answer(result["second_result"])
    assert result["result"] == result["second_result"]
    assert result["tracing_enabled_after"] is False
    assert result["tracer_is_none"] is True
    assert result["client_created"] is False
    # Probe timeout is ~2s; leave headroom for process startup and the query.
    assert result["elapsed_s"] < 8.0
    assert result["second_elapsed_s"] < 3.0


def test_missing_langfuse_package_still_answers(tmp_path: Path):
    result = _run({"mode": "no_langfuse", "work_root": str(tmp_path)})
    assert result["error"] is None
    assert result["network_attempts"] == []
    assert result["rag_imported"] is True
    assert result["tracing_enabled"] is False
    assert result["tracer_is_none"] is True
    assert result["client_created"] is False
    _assert_happy_answer(result["result"])
