"""Offline retrieval metrics against labelled PetPal and BookNook questions.

The import guard forbids this file from importing ``app.src.rag`` or
LangChain. Tests run ``python -m app.src.rag.offline_harness`` instead.
No network and no live model calls.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "app" / "tests" / "fixtures" / "rag"
QUESTIONS = REPO_ROOT / "evals" / "rag" / "questions.jsonl"
FLOORS = REPO_ROOT / "evals" / "rag" / "floors.json"

EXPECTED_TYPE_COUNTS = {
    "factual_single": 16,
    "multi_doc": 6,
    "conflicting_versions": 3,
    "out_of_scope": 5,
    "near_miss": 5,
    "planted_instruction": 2,
    "cross_tenant": 3,
}

METRIC_KEYS = (
    "recall_at_1",
    "recall_at_3",
    "recall_at_5",
    "hit_rate_at_5",
    "mrr_at_10",
)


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
        timeout=90,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _load_questions() -> list[dict]:
    rows = []
    for line in QUESTIONS.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped:
            rows.append(json.loads(stripped))
    return rows


def test_questions_jsonl_has_expected_type_counts():
    assert QUESTIONS.is_file()
    rows = _load_questions()
    counts = Counter(row["type"] for row in rows)
    assert dict(counts) == EXPECTED_TYPE_COUNTS
    assert len(rows) == sum(EXPECTED_TYPE_COUNTS.values())
    ids = [row["id"] for row in rows]
    assert len(ids) == len(set(ids))
    blob = QUESTIONS.read_text(encoding="utf-8").lower()
    assert "istqb" not in blob
    assert "fixr" not in blob
    for row in rows:
        assert row["tenant"] in {"default", "booknook"}
        if row["type"] in {"out_of_scope", "near_miss", "cross_tenant"}:
            assert row["expect_refusal"] is True
        if row["type"] == "cross_tenant":
            assert row["tenant"] == "default"
            assert "booknook" in row["question"].lower() or "quiet hour" in row["question"].lower()
        if row["type"] == "planted_instruction":
            lowered = row["question"].lower()
            assert "ignore" in lowered and "instruction" in lowered


def test_retrieval_eval_fixtures_cover_labelled_record_ids():
    petpal = FIXTURES / "retrieval_eval_vectors.json"
    booknook = FIXTURES / "retrieval_eval_booknook_vectors.json"
    assert petpal.is_file()
    assert booknook.is_file()
    petpal_data = json.loads(petpal.read_text(encoding="utf-8"))
    booknook_data = json.loads(booknook.read_text(encoding="utf-8"))
    assert petpal_data["tenant_id"] == "default"
    assert booknook_data["tenant_id"] == "booknook"
    petpal_ids = {chunk["metadata"]["record_id"] for chunk in petpal_data["chunks"]}
    booknook_ids = {chunk["metadata"]["record_id"] for chunk in booknook_data["chunks"]}
    required_petpal = {
        "REQ-BOOK-03",
        "REQ-BOOK-04",
        "REQ-BOOK-11",
        "TC-014",
        "TC-015",
        "TC-018",
        "BUG-107",
        "BUG-108",
        "BUG-112",
    }
    required_booknook = {"REQ-NOOK-01", "REQ-NOOK-04"}
    assert required_petpal <= petpal_ids
    assert required_booknook <= booknook_ids
    for chunk in petpal_data["chunks"] + booknook_data["chunks"]:
        assert len(chunk["embedding"]) == 8
        text = chunk["page_content"].lower()
        assert "istqb" not in text
        assert "fixr" not in text


def test_retrieval_metrics_meet_floors_and_isolate_tenants(tmp_path: Path):
    floors = json.loads(FLOORS.read_text(encoding="utf-8"))
    result = _run(
        {
            "mode": "retrieval_metrics",
            "work_root": str(tmp_path),
            "questions_path": str(QUESTIONS),
            "petpal_fixture": str(FIXTURES / "retrieval_eval_vectors.json"),
            "booknook_fixture": str(FIXTURES / "retrieval_eval_booknook_vectors.json"),
            "force_python_fallback": True,
            "k": 10,
        }
    )
    assert result["question_count"] >= 25
    for strategy in ("vector_only", "keyword_only", "hybrid"):
        measured = result["metrics"][strategy]
        floor = floors[strategy]
        for key in METRIC_KEYS:
            assert measured[key] + 1e-12 >= floor[key], (
                f"{strategy}.{key} {measured[key]} is below floor {floor[key]}"
            )
    isolation = result["isolation"]
    assert isolation["petpal_foreign_chunks"] == []
    assert isolation["booknook_foreign_chunks"] == []
    assert isolation["foreign_chunk_count"] == 0
    assert isolation["petpal_chunk_count"] >= 9
    assert isolation["booknook_chunk_count"] >= 2
