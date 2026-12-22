#!/usr/bin/env python3
"""Upload the PetPal RAG question set to a Langfuse dataset.

This script is for local, optional evaluation work only. It is NEVER run in
CI. Langfuse is not a required dependency of the app, the tests, or the
pipelines.

Reads questions from ``evals/rag/questions.jsonl`` when that file exists.
Records deterministic placeholder scores for citation and refusal shape.
Does not contain API keys: set LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY,
and LANGFUSE_HOST in the environment before running.

    PYTHONPATH=. python scripts/langfuse_rag_dataset.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
QUESTIONS_PATH = REPO_ROOT / "evals" / "rag" / "questions.jsonl"
DATASET_NAME = "qap-petpal-rag"


def _in_ci() -> bool:
    markers = (
        "CI",
        "GITHUB_ACTIONS",
        "BITBUCKET_BUILD_NUMBER",
        "BUILD_BUILDID",
    )
    return any((os.getenv(name) or "").strip() for name in markers)


def _keys_present() -> bool:
    return bool(
        (os.getenv("LANGFUSE_PUBLIC_KEY") or "").strip()
        and (os.getenv("LANGFUSE_SECRET_KEY") or "").strip()
        and (os.getenv("LANGFUSE_HOST") or "").strip()
    )


def _load_questions(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{path}:{line_no}: invalid JSON ({exc})") from exc
        if not isinstance(payload, dict):
            raise SystemExit(f"{path}:{line_no}: expected a JSON object")
        rows.append(payload)
    return rows


def _item_id(row: dict[str, Any], index: int) -> str:
    for key in ("id", "qid", "question_id"):
        value = row.get(key)
        if value:
            return str(value)
    return f"petpal-{index:03d}"


def _question_text(row: dict[str, Any]) -> str:
    for key in ("question", "input", "query"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, dict) and value.get("question"):
            return str(value["question"])
    return ""


def _expected_output(row: dict[str, Any]) -> dict[str, Any]:
    expected = row.get("expected_output") or row.get("expected") or {}
    if not isinstance(expected, dict):
        expected = {"value": expected}
    refused = row.get("expected_refusal")
    if refused is None:
        refused = expected.get("refused")
    citations = expected.get("citations") or row.get("expected_citations") or []
    return {
        "refused": bool(refused) if refused is not None else None,
        "citations": citations,
        "answer": expected.get("answer"),
    }


def _placeholder_scores(expected: dict[str, Any]) -> list[tuple[str, float, str]]:
    """Deterministic citation/refusal placeholders, not live model grades."""
    refused = expected.get("refused")
    citations = expected.get("citations") or []
    refusal_score = 1.0 if refused is True else 0.0 if refused is False else 0.5
    citation_score = 1.0 if citations else (1.0 if refused is True else 0.0)
    return [
        (
            "refusal_placeholder",
            refusal_score,
            "Deterministic placeholder: 1 when the item expects a refusal.",
        ),
        (
            "citation_placeholder",
            citation_score,
            "Deterministic placeholder: 1 when citations are expected or a refusal has none.",
        ),
    ]


def main() -> int:
    if _in_ci():
        print(
            "scripts/langfuse_rag_dataset.py is local-only and is never run in CI.",
            file=sys.stderr,
        )
        return 2
    if not _keys_present():
        print(
            "Langfuse env is unset. Set LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, "
            "and LANGFUSE_HOST to upload the PetPal dataset. Skipping.",
            file=sys.stderr,
        )
        return 1
    try:
        from langfuse import Langfuse
    except ImportError:
        print(
            "The optional langfuse package is not installed. "
            "Install langfuse==5.3.0 locally if you want to upload datasets. Skipping.",
            file=sys.stderr,
        )
        return 1
    if not QUESTIONS_PATH.is_file():
        print(
            f"Question file not found: {QUESTIONS_PATH}. "
            "Add evals/rag/questions.jsonl before uploading. Skipping.",
            file=sys.stderr,
        )
        return 1

    questions = _load_questions(QUESTIONS_PATH)
    client = Langfuse(
        public_key=os.environ["LANGFUSE_PUBLIC_KEY"].strip(),
        secret_key=os.environ["LANGFUSE_SECRET_KEY"].strip(),
        host=os.environ["LANGFUSE_HOST"].strip(),
        timeout=10,
    )
    client.create_dataset(
        name=DATASET_NAME,
        description="PetPal synthetic RAG questions for optional local Langfuse evals.",
        metadata={"source": "evals/rag/questions.jsonl", "tenant": "default"},
    )
    uploaded = 0
    for index, row in enumerate(questions, start=1):
        item_id = _item_id(row, index)
        question = _question_text(row)
        expected = _expected_output(row)
        client.create_dataset_item(
            dataset_name=DATASET_NAME,
            id=item_id,
            input={"question": question, "tenant_id": row.get("tenant_id") or "default"},
            expected_output=expected,
            metadata={
                "placeholder_scores": True,
                "tags": row.get("tags") or [],
            },
        )
        for name, value, comment in _placeholder_scores(expected):
            # Dataset-level placeholder scores need a trace; record them as
            # item metadata-style comments on a short local trace instead.
            with client.start_as_current_observation(
                name=f"dataset-placeholder:{item_id}",
                as_type="span",
                metadata={"dataset": DATASET_NAME, "item_id": item_id},
            ) as span:
                span.update(output={"score_name": name, "value": value})
                score = getattr(client, "create_score", None)
                trace_id = getattr(span, "trace_id", None)
                if callable(score) and trace_id:
                    score(
                        name=name,
                        value=value,
                        trace_id=trace_id,
                        comment=comment,
                        data_type="NUMERIC",
                    )
        uploaded += 1
    flush = getattr(client, "flush", None)
    if callable(flush):
        flush()
    print(f"Uploaded {uploaded} PetPal items to Langfuse dataset {DATASET_NAME!r}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
