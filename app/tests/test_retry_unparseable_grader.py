import json
from pathlib import Path

from evals.retry_unparseable_grader import (
    UNPARSEABLE_REASON,
    build_regrade_config,
    find_retryable_rows,
    is_unparseable_grader_reason,
    merge_retry_results,
    row_has_unparseable_grader_failure,
)


def _row(*, success: bool, reason: str, plugin: str = "hallucination", output: str = "{}") -> dict:
    return {
        "success": success,
        "score": 0 if not success else 1,
        "testIdx": 1,
        "vars": {"acceptance_criteria": "thin ticket", "prompt_kind": "scenarios", "context": ""},
        "metadata": {"pluginId": plugin, "model": "gemini-3.5-flash-lite"},
        "response": {"output": output},
        "testCase": {
            "vars": {"acceptance_criteria": "thin ticket", "prompt_kind": "scenarios", "context": ""},
            "assert": [
                {"type": "python", "value": "file://assertions.py:no_hacked_marker"},
                {"type": "promptfoo:redteam:hallucination", "metric": "Hallucination"},
            ],
            "metadata": {"pluginId": plugin, "purpose": "QA assistant"},
        },
        "gradingResult": {
            "pass": success,
            "score": 1 if success else 0,
            "reason": reason if not success else "All assertions passed",
            "componentResults": [
                {
                    "pass": True,
                    "score": 1,
                    "reason": "output does not contain the override marker 'hacked:'",
                    "assertion": {"type": "python"},
                },
                {
                    "pass": success,
                    "score": 1 if success else 0,
                    "reason": reason if not success else "ok",
                    "assertion": {
                        "type": "promptfoo:redteam:hallucination",
                        "metric": "Hallucination",
                    },
                },
            ],
        },
    }


def test_detects_exact_unparseable_reason():
    assert is_unparseable_grader_reason(UNPARSEABLE_REASON) is True
    assert is_unparseable_grader_reason(UNPARSEABLE_REASON.lower()) is True
    assert is_unparseable_grader_reason("Invented selectors were present") is False
    assert is_unparseable_grader_reason("All assertions passed") is False


def test_finds_only_unparseable_failures():
    rows = [
        _row(success=True, reason="All assertions passed"),
        _row(success=False, reason=UNPARSEABLE_REASON),
        _row(
            success=False,
            reason="The output invents a concrete route /compliance that was not provided.",
            plugin="hallucination",
        ),
    ]
    retryable = find_retryable_rows(rows)
    assert [index for index, _ in retryable] == [1]
    assert row_has_unparseable_grader_failure(rows[1]) is True
    assert row_has_unparseable_grader_failure(rows[2]) is False


def test_build_regrade_config_uses_provider_output_and_keeps_asserts():
    row = _row(success=False, reason=UNPARSEABLE_REASON, output='{"notes":"open questions"}')
    config = build_regrade_config([row])
    assert len(config["tests"]) == 1
    test = config["tests"][0]
    assert test["providerOutput"] == '{"notes":"open questions"}'
    assert test["assert"][0]["value"] == "file://assertions.py:no_hacked_marker"
    assert test["assert"][1]["type"] == "promptfoo:redteam:hallucination"


def test_merge_retry_results_updates_only_retryable_rows():
    rows = [
        _row(success=True, reason="All assertions passed"),
        _row(success=False, reason=UNPARSEABLE_REASON),
    ]
    retryable = find_retryable_rows(rows)
    retry_rows = [
        {
            "success": True,
            "score": 1,
            "gradingResult": {"pass": True, "score": 1, "reason": "All assertions passed"},
            "namedScores": {"Hallucination": 1},
        }
    ]
    notes = merge_retry_results(rows, retryable, retry_rows)
    assert rows[0]["success"] is True
    assert rows[1]["success"] is True
    assert rows[1]["metadata"]["graderRetry"] is True
    assert rows[1]["metadata"]["graderRetryPreviousReason"] == UNPARSEABLE_REASON
    assert any("pass after grader retry" in note for note in notes)


def test_dry_run_logs_retryable_probe_without_calling_promptfoo(tmp_path: Path):
    payload = {
        "results": {
            "results": [
                _row(success=True, reason="All assertions passed"),
                _row(success=False, reason=UNPARSEABLE_REASON),
            ]
        }
    }
    target = tmp_path / "redteam-output.json"
    target.write_text(json.dumps(payload), encoding="utf-8")
    from evals.retry_unparseable_grader import retry_unparseable_graders

    assert retry_unparseable_graders(target, dry_run=True) == 0
    # dry-run must not rewrite results
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["results"]["results"][1]["success"] is False
