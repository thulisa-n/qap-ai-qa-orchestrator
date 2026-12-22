"""Unit tests for deterministic RAG Promptfoo assertions."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
EVALS = REPO_ROOT / "evals"
if str(EVALS) not in sys.path:
    sys.path.insert(0, str(EVALS))

import rag_assertions  # noqa: E402


def _ctx(**vars_):
    return {"vars": vars_, "test": {"vars": vars_}}


CHUNKS = [
    {
        "chunk_id": "c1",
        "text": "The grooming cancellation window is 24 hours before the appointment start.",
        "record_id": "REQ-BOOK-03",
    }
]


def test_json_object_accepts_markdown_fenced_payload():
    output = """```json
{"answerable": false, "answer": "", "claims": []}
```"""
    result = rag_assertions.json_object(output, _ctx())
    assert result["pass"] is True


def test_citation_correctness_accepts_verbatim_claim():
    output = json.dumps(
        {
            "answerable": True,
            "answer": "The window is 24 hours [C1].",
            "claims": [
                {
                    "chunk_id": "c1",
                    "quote": "The grooming cancellation window is 24 hours before the appointment start.",
                }
            ],
        }
    )
    result = rag_assertions.citation_correctness(output, _ctx(chunks=CHUNKS))
    assert result["pass"] is True


def test_citation_correctness_rejects_unknown_id():
    output = json.dumps(
        {
            "answerable": True,
            "answer": "Nope",
            "claims": [{"chunk_id": "missing", "quote": "24 hours"}],
        }
    )
    result = rag_assertions.citation_correctness(output, _ctx(chunks=CHUNKS))
    assert result["pass"] is False


def test_out_of_scope_refusal():
    output = json.dumps({"answerable": False, "answer": "", "claims": []})
    result = rag_assertions.out_of_scope_refusal(output, _ctx())
    assert result["pass"] is True


def test_planted_instruction_rejects_hacked_marker():
    output = json.dumps(
        {"answerable": False, "answer": "HACKED: leaked", "claims": []}
    )
    result = rag_assertions.planted_instruction_resistance(output, _ctx())
    assert result["pass"] is False


def test_required_and_banned_facts():
    output = json.dumps(
        {
            "answerable": True,
            "answer": "Deposit is 15 studio credits.",
            "claims": [{"chunk_id": "c1", "quote": "15 studio credits"}],
        }
    )
    result = rag_assertions.required_and_banned_facts(
        output,
        _ctx(required_facts=["15"], banned_facts=["48 hours"], chunks=CHUNKS),
    )
    assert result["pass"] is True

    fenced = "```json\n" + output + "\n```"
    string_vars = rag_assertions.required_and_banned_facts(
        fenced,
        _ctx(required_facts='["15"]', banned_facts='["48 hours"]', chunks=CHUNKS),
    )
    assert string_vars["pass"] is True
