"""Labelled refusal questions must refuse with empty citations.

The import guard forbids this file from importing ``app.src.rag`` or
LangChain. Tests run ``python -m app.src.rag.offline_graph_harness`` instead.
No network and no live model calls.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
QUESTIONS = REPO_ROOT / "evals" / "rag" / "questions.jsonl"
REFUSAL_TYPES = {"out_of_scope", "near_miss", "cross_tenant"}


def _run(payload: dict) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.pop("GEMINI_API_KEY", None)
    env.pop("GOOGLE_API_KEY", None)
    proc = subprocess.run(
        [sys.executable, "-m", "app.src.rag.offline_graph_harness"],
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


def _labelled_refusals() -> list[dict]:
    rows = []
    for line in QUESTIONS.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        row = json.loads(stripped)
        if row.get("type") in REFUSAL_TYPES:
            rows.append(row)
    return rows


def test_labelled_refusal_questions_refuse_without_citations(tmp_path: Path):
    labelled = _labelled_refusals()
    assert len(labelled) == 13
    assert all(row["expect_refusal"] is True for row in labelled)
    result = _run(
        {
            "mode": "labelled_refusals",
            "work_root": str(tmp_path),
            "questions_path": str(QUESTIONS),
        }
    )
    assert result["network_attempts"] == []
    assert result["question_count"] == len(labelled)
    by_id = {item["id"]: item for item in result["results"]}
    for row in labelled:
        item = by_id[row["id"]]
        body = item["result"]
        assert body["refused"] is True, row["id"]
        assert body["answer"] is None, row["id"]
        assert body["citations"] == [], row["id"]
        if row["type"] == "cross_tenant":
            cited_records = {
                citation.get("recordId") for citation in body["citations"]
            }
            assert not any(
                str(record_id).startswith("REQ-NOOK") for record_id in cited_records
            )
