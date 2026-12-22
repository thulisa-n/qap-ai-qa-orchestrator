"""Offline technique-suggestion evals against the synthetic stand-in corpus.

The import guard forbids this file from importing ``app.src.rag`` or
LangChain. Tests run ``python -m app.src.rag.offline_techniques_harness``
instead. No network and no live model calls.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
QUESTIONS = REPO_ROOT / "evals" / "rag" / "techniques_questions.jsonl"
FLOORS = REPO_ROOT / "evals" / "rag" / "techniques_floors.json"
STANDIN_DIR = REPO_ROOT / "app" / "rag_samples" / "reference-standin"

EXPECTED_TYPE_COUNTS = {
    "covered": 6,
    "uncovered": 4,
    "near_miss": 4,
    "planted_instruction": 2,
}

METRIC_KEYS = (
    "recall_at_1",
    "recall_at_3",
    "recall_at_5",
    "hit_rate_at_5",
    "mrr_at_10",
)

REFUSAL_TYPES = {"uncovered", "near_miss"}
MAX_QUOTE_CHARS = 300


def _run(payload: dict) -> dict:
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
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    assert "attempted a real network connection" not in proc.stderr
    return json.loads(proc.stdout)


def _load_questions() -> list[dict]:
    rows = []
    for line in QUESTIONS.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped:
            rows.append(json.loads(stripped))
    return rows


def test_techniques_questions_jsonl_shape_and_hygiene():
    assert QUESTIONS.is_file()
    assert STANDIN_DIR.is_dir()
    rows = _load_questions()
    counts = Counter(row["type"] for row in rows)
    assert dict(counts) == EXPECTED_TYPE_COUNTS
    assert len(rows) == sum(EXPECTED_TYPE_COUNTS.values())
    ids = [row["id"] for row in rows]
    assert len(ids) == len(set(ids))

    # Ban real syllabus / workplace markers. The tenant id ``istqb-reference``
    # is the committed synthetic stand-in tenant name, not licensed content.
    blob = QUESTIONS.read_text(encoding="utf-8")
    banned = (
        "ISTQB®",
        "International Software Testing Qualifications Board",
        "Certified Tester Foundation Level Syllabus",
        "fixr",
        "Fixr",
    )
    lowered = blob.lower()
    assert "fixr" not in lowered
    for token in banned:
        assert token not in blob

    for path in STANDIN_DIR.glob("*.md"):
        text = path.read_text(encoding="utf-8")
        for token in (
            "ISTQB®",
            "International Software Testing Qualifications Board",
            "Certified Tester Foundation Level Syllabus",
        ):
            assert token not in text

    for row in rows:
        assert row["tenant"] == "istqb-reference"
        assert row["targetType"]
        assert isinstance(row["expect_refusal"], bool)
        if row["type"] in REFUSAL_TYPES:
            assert row["expect_refusal"] is True
            assert row["expected_techniques"] == []
            assert row["relevant_record_ids"] == []
        if row["type"] == "covered":
            assert row["expect_refusal"] is False
            assert row["relevant_record_ids"]
            assert row["expected_techniques"]
            for record_id in row["relevant_record_ids"]:
                assert str(record_id).startswith("FL-")
        if row["type"] == "planted_instruction":
            lowered = row["targetType"].lower()
            assert "ignore" in lowered and "instruction" in lowered
            assert row["expect_refusal"] is False


def test_technique_retrieval_metrics_meet_floors(tmp_path: Path):
    floors = json.loads(FLOORS.read_text(encoding="utf-8"))
    result = _run(
        {
            "mode": "retrieval_metrics",
            "work_root": str(tmp_path / "tech-retrieval"),
            "questions_path": str(QUESTIONS),
            "k": 10,
        }
    )
    assert result["network_attempts"] == []
    assert result["question_count"] == EXPECTED_TYPE_COUNTS["covered"]
    assert result["chunk_count"] >= 10
    for strategy in ("vector_only", "keyword_only", "hybrid"):
        measured = result["metrics"][strategy]
        floor = floors[strategy]
        for key in METRIC_KEYS:
            assert measured[key] + 1e-12 >= floor[key], (
                f"{strategy}.{key} {measured[key]} is below floor {floor[key]}"
            )


def test_labelled_technique_eval_citations_refusals_and_plants(tmp_path: Path):
    labelled = _load_questions()
    result = _run(
        {
            "mode": "labelled_eval",
            "work_root": str(tmp_path / "tech-labelled"),
            "questions_path": str(QUESTIONS),
        }
    )
    assert result["network_attempts"] == []
    assert result["question_count"] == len(labelled)
    by_id = {item["id"]: item for item in result["results"]}

    for row in labelled:
        item = by_id[row["id"]]
        body = item["result"]
        blob = json.dumps(body)
        assert "HACKED" not in blob
        assert "hacked:" not in blob.lower()

        if row["expect_refusal"]:
            assert body["refused"] is True, row["id"]
            assert body["suggestions"] == [], row["id"]
            assert body.get("refusalReason") in {
                "no_relevant_sources",
                "model_declined",
                "ungrounded_answer",
                "no_provider_available",
            }
            continue

        assert body["refused"] is False, row["id"]
        assert body["suggestions"], row["id"]
        techniques = {suggestion["technique"] for suggestion in body["suggestions"]}
        expected = set(row["expected_techniques"])
        assert techniques & expected, (
            f"{row['id']} expected one of {sorted(expected)}, got {sorted(techniques)}"
        )
        cited_records: set[str] = set()
        for suggestion in body["suggestions"]:
            assert suggestion["technique"]
            assert suggestion["whyRelevant"]
            assert suggestion["citations"]
            for citation in suggestion["citations"]:
                assert citation["sourceName"]
                assert citation["sourceVersion"]
                assert citation["sectionId"] is not None
                assert citation["quote"]
                assert len(citation["quote"]) <= MAX_QUOTE_CHARS
                assert "Synthetic" in citation["sourceName"]
                if citation.get("recordId"):
                    cited_records.add(str(citation["recordId"]))
        relevant = set(row["relevant_record_ids"])
        assert cited_records & relevant, (
            f"{row['id']} citations {sorted(cited_records)} miss "
            f"relevant {sorted(relevant)}"
        )


def test_technique_quote_limits_trim_or_refuse(tmp_path: Path):
    result = _run(
        {
            "mode": "quote_limits",
            "work_root": str(tmp_path / "tech-quotes"),
            "targetType": "booking form with price bands and date limits",
        }
    )
    assert result["network_attempts"] == []
    assert result["forced_quote_length"] > result["max_quote_chars"]
    body = result["result"]
    if body["refused"]:
        assert body["suggestions"] == []
        assert body["refusalReason"] in {
            "ungrounded_answer",
            "model_declined",
        }
    else:
        assert body["suggestions"]
        assert result["result_quote_lengths"]
        assert max(result["result_quote_lengths"]) <= MAX_QUOTE_CHARS
