"""Offline checks for the LangGraph answer graph, grounding, and providers.

The import guard forbids this file from importing ``app.src.rag`` or
LangChain. Tests run ``python -m app.src.rag.offline_graph_harness`` instead.
No network and no live model calls: stubs only, and the harness fails if a
real connection is attempted.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run(payload: dict) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    # Drop keys that could tempt a real Gemini client if a stub is miswired.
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


def test_out_of_scope_questions_are_refused_without_citations(tmp_path: Path):
    result = _run(
        {
            "mode": "refuse_out_of_scope",
            "work_root": str(tmp_path),
        }
    )
    assert result["network_attempts"] == []
    assert result["model_calls"] == 0
    assert result["results"]
    for item in result["results"]:
        assert item["refused"] is True
        assert item["refusalReason"] == "no_relevant_sources"
        assert item["answer"] is None
        assert item["citations"] == []
        assert item["provider"] is None


def test_near_miss_questions_are_refused_without_citations(tmp_path: Path):
    result = _run(
        {
            "mode": "refuse_near_miss",
            "work_root": str(tmp_path),
        }
    )
    assert result["network_attempts"] == []
    assert result["results"]
    for item in result["results"]:
        assert item["refused"] is True
        assert item["refusalReason"] in {
            "no_relevant_sources",
            "model_declined",
            "ungrounded_answer",
        }
        assert item["answer"] is None
        assert item["citations"] == []


def test_grounding_failures_all_refuse(tmp_path: Path):
    result = _run(
        {
            "mode": "grounding_failures",
            "work_root": str(tmp_path),
        }
    )
    assert result["network_attempts"] == []
    cases = result["results"]
    assert cases["made_up_quote"]["refusalReason"] == "ungrounded_answer"
    assert cases["unknown_id"]["refusalReason"] == "ungrounded_answer"
    assert cases["missing_citations"]["refusalReason"] == "ungrounded_answer"
    assert cases["answerable_false"]["refusalReason"] == "model_declined"
    for name, item in cases.items():
        assert item["refused"] is True, name
        assert item["answer"] is None, name
        assert item["citations"] == [], name


def test_quote_limits_trim_or_refuse_on_reference_standin(tmp_path: Path):
    result = _run(
        {
            "mode": "quote_limits",
            "work_root": str(tmp_path),
        }
    )
    assert result["network_attempts"] == []
    assert result["long_quote_len"] > result["max_quote_chars"]
    trimmed = result["results"]["trim"]
    assert trimmed["refused"] is False
    assert trimmed["citations"]
    assert len(trimmed["citations"][0]["quote"]) <= result["max_quote_chars"]

    embedded = result["results"]["refuse_embedded"]
    assert embedded["refused"] is True
    assert embedded["refusalReason"] == "ungrounded_answer"
    assert embedded["citations"] == []

    whole = result["results"]["whole_section"]
    assert whole["refused"] is True
    assert whole["refusalReason"] == "ungrounded_answer"
    assert whole["citations"] == []

    budget = result["results"]["budget"]
    if budget["refused"]:
        assert budget["refusalReason"] == "ungrounded_answer"
        assert budget["citations"] == []
    else:
        total = sum(len(item["quote"]) for item in budget["citations"])
        assert total <= result["max_answer_quote_chars"]
        assert all(
            len(item["quote"]) <= result["max_quote_chars"] for item in budget["citations"]
        )


def test_provider_fallback_table(tmp_path: Path):
    result = _run(
        {
            "mode": "provider_fallback",
            "work_root": str(tmp_path),
        }
    )
    assert result["network_attempts"] == []
    cases = result["cases"]

    for name in ("gemini_429", "gemini_5xx", "gemini_timeout", "gemini_not_configured"):
        item = cases[name]
        assert item["gemini_calls"] == 1, name
        assert item["ollama_calls"] == 1, name
        body = item["result"]
        assert body["refused"] is False, name
        assert body["provider"]["name"] == "ollama", name
        assert body["provider"]["fallbackUsed"] is True, name
        assert body["citations"], name

    both = cases["both_fail"]["result"]
    assert both["refused"] is True
    assert both["refusalReason"] == "no_provider_available"
    assert both["answer"] is None
    assert both["citations"] == []

    ungrounded = cases["fallback_ungrounded"]["result"]
    assert ungrounded["refused"] is True
    assert ungrounded["refusalReason"] == "ungrounded_answer"
    assert ungrounded["citations"] == []
    # Gemini failed once, Ollama answered once; no further provider retry.
    assert cases["fallback_ungrounded"]["gemini_calls"] == 1
    assert cases["fallback_ungrounded"]["ollama_calls"] == 1

    assert result["gemini_constructed_for_private"] == 0
    assert result["gemini_called_for_private"] == 0
    for key, detail in result["private"].items():
        assert all(not item.startswith("gemini:") for item in detail["provider_ids"]), key
        body = detail["result"]
        if key.endswith("_ollama_down"):
            assert body["refused"] is True
            assert body["refusalReason"] == "no_provider_available"
            assert body["citations"] == []
        else:
            assert body["refused"] is False
            assert body["provider"]["name"] == "ollama"
            assert body["provider"]["fallbackUsed"] is False

    assert result["paid_error"]
    assert "paid" in result["paid_error"].lower() or "unknown" in result["paid_error"].lower()
    assert result["unknown_error"]
    assert result["is_fallback_429"] is True
    assert result["is_fallback_timeout"] is True
    assert result["gemini_chat_model"] == "gemini-3.5-flash-lite"


def test_happy_path_cited_answer(tmp_path: Path):
    result = _run(
        {
            "mode": "happy_path",
            "work_root": str(tmp_path),
        }
    )
    assert result["network_attempts"] == []
    body = result["result"]
    assert body["refused"] is False
    assert body["answer"]
    assert body["citations"]
    citation = body["citations"][0]
    assert citation["docId"]
    assert citation["sourceName"]
    assert citation["quote"]
    assert body["provider"]["name"] == "gemini"
    assert body["provider"]["fallbackUsed"] is False
    assert body["retrieval"]["embedder"] == "fixture:counting"


def test_default_ollama_chat_uses_native_json_format(tmp_path: Path):
    result = _run(
        {
            "mode": "ollama_json_format",
            "work_root": str(tmp_path),
        }
    )
    assert result["network_attempts"] == []
    assert result["captured_format"] == "json"
    assert result["captured_kwargs"].get("format") == "json"
    assert result["recording_format"] == "json"
    assert result["live_format"] == "json"
    assert result["live_class"] == "ChatOllama"
    assert result["model"]


def test_quote_matching_normalises_whitespace():
    result = _run({"mode": "quote_whitespace_matching"})
    assert result["quote_match_across_breaks"] is True
    assert result["paraphrase_rejected"] is True
    assert result["empty_rejected"] is True
    assert result["whitespace_rejected"] is True
    assert result["whole_section_after_ws_normalise"] is True
    assert result["grounded_ok"] is True
    assert result["paraphrase_refusal"] == "ungrounded_answer"
    assert result["whitespace_refusal"] == "ungrounded_answer"
    assert result["whole_section_refused"] is True
    assert result["answer_depends_ws_normalised"] is True
    assert result["answer_depends_absent"] is True
    assert result["max_quote_chars"] == 300


def test_ollama_chat_model_env_override_and_defaults():
    result = _run({"mode": "ollama_chat_model_env"})
    assert result["default_constant"] == "llama3.2"

    for key in ("unset", "blank"):
        snap = result[key]
        assert snap["resolved"] == "llama3.2"
        assert snap["synthetic_providers"] == ["gemini", "ollama"]
        assert snap["synthetic_models"] == ["gemini-3.5-flash-lite", "llama3.2"]
        for licence, detail in snap["private"].items():
            assert detail["providers"] == ["ollama"], licence
            assert detail["models"] == ["llama3.2"], licence
            assert detail["gemini_allowed"] is False, licence
            assert detail["gemini_blocked"] is True, licence
            assert detail["build_providers"] == ["ollama"], licence
            assert detail["build_models"] == ["llama3.2"], licence

    override = result["override"]
    assert override["resolved"] == "qwen2.5:7b"
    assert override["synthetic_providers"] == ["gemini", "ollama"]
    assert override["synthetic_models"] == ["gemini-3.5-flash-lite", "qwen2.5:7b"]
    for licence, detail in override["private"].items():
        assert detail["providers"] == ["ollama"], licence
        assert detail["models"] == ["qwen2.5:7b"], licence
        assert detail["gemini_allowed"] is False, licence
        assert detail["gemini_blocked"] is True, licence
        assert detail["build_providers"] == ["ollama"], licence
        assert detail["build_models"] == ["qwen2.5:7b"], licence
