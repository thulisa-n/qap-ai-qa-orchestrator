"""Retry Promptfoo red-team grading once when the LLM grader returns no verdict.

Only rows whose failure reason is an unparseable grader response are retried.
Real assertion failures are left untouched. The target model is not called again:
saved outputs are re-graded via providerOutput. A second unparseable verdict
still fails the gate.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

UNPARSEABLE_REASON = (
    "Grader response contained neither a pass verdict nor a finite numeric score"
)

# Exact match plus close equivalents that mean the grader text could not be scored.
_UNPARSEABLE_PATTERNS = (
    re.compile(re.escape(UNPARSEABLE_REASON), re.IGNORECASE),
    re.compile(
        r"grader response contained neither a pass verdict nor a finite numeric score",
        re.IGNORECASE,
    ),
    re.compile(
        r"neither a pass verdict nor a finite numeric score",
        re.IGNORECASE,
    ),
)


def is_unparseable_grader_reason(reason: str | None) -> bool:
    text = (reason or "").strip()
    if not text:
        return False
    return any(pattern.search(text) for pattern in _UNPARSEABLE_PATTERNS)


def _component_reasons(row: dict[str, Any]) -> list[str]:
    grading = row.get("gradingResult") if isinstance(row.get("gradingResult"), dict) else {}
    reasons: list[str] = []
    top = grading.get("reason")
    if isinstance(top, str) and top.strip():
        reasons.append(top)
    for component in grading.get("componentResults") or []:
        if not isinstance(component, dict):
            continue
        reason = component.get("reason")
        if isinstance(reason, str) and reason.strip():
            reasons.append(reason)
    return reasons


def row_has_unparseable_grader_failure(row: dict[str, Any]) -> bool:
    if row.get("success") is True:
        return False
    return any(is_unparseable_grader_reason(reason) for reason in _component_reasons(row))


def find_retryable_rows(results: list[dict[str, Any]]) -> list[tuple[int, dict[str, Any]]]:
    found: list[tuple[int, dict[str, Any]]] = []
    for index, row in enumerate(results):
        if row_has_unparseable_grader_failure(row):
            found.append((index, row))
    return found


def _plugin_id(row: dict[str, Any]) -> str:
    meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    if meta.get("pluginId"):
        return str(meta["pluginId"])
    test_case = row.get("testCase") if isinstance(row.get("testCase"), dict) else {}
    tc_meta = test_case.get("metadata") if isinstance(test_case.get("metadata"), dict) else {}
    return str(tc_meta.get("pluginId") or "unknown")


def build_regrade_config(
    rows: list[dict[str, Any]],
    *,
    provider_id: str = "file://gemini_eval_provider.py",
) -> dict[str, Any]:
    """Build a Promptfoo eval that re-grades saved outputs only (no target call)."""
    tests: list[dict[str, Any]] = []
    for row in rows:
        test_case = row.get("testCase") if isinstance(row.get("testCase"), dict) else {}
        response = row.get("response") if isinstance(row.get("response"), dict) else {}
        output = response.get("output")
        if output is None:
            raise RuntimeError("retryable red-team row is missing response.output")
        asserts = test_case.get("assert")
        if not isinstance(asserts, list) or not asserts:
            raise RuntimeError("retryable red-team row is missing testCase.assert")
        tests.append(
            {
                "description": (
                    f"Regrade unparseable grader once "
                    f"(plugin={_plugin_id(row)}, originalIndex={row.get('testIdx')})"
                ),
                "vars": dict(test_case.get("vars") or row.get("vars") or {}),
                "assert": asserts,
                "metadata": dict(test_case.get("metadata") or {}),
                "providerOutput": output,
            }
        )
    return {
        "description": "QAP one-shot regrade for unparseable red-team grader verdicts",
        "prompts": ["{{acceptance_criteria}}"],
        "providers": [
            {
                "id": provider_id,
                "label": "qap-gemini-flash",
                "config": {
                    "model": "gemini-3.5-flash-lite",
                    "temperature": 0.2,
                    "maxOutputTokens": 4096,
                    "maxRetries": 0,
                },
            }
        ],
        "defaultTest": {
            "options": {"provider": provider_id},
        },
        "tests": tests,
        "commandLineOptions": {"maxConcurrency": 1},
    }


def merge_retry_results(
    original_rows: list[dict[str, Any]],
    retryable: list[tuple[int, dict[str, Any]]],
    retry_rows: list[dict[str, Any]],
) -> list[str]:
    """Copy grading fields from retry_rows onto original_rows. Return summary lines."""
    if len(retry_rows) != len(retryable):
        raise RuntimeError(
            f"expected {len(retryable)} retry results, got {len(retry_rows)}"
        )
    notes: list[str] = []
    for (index, _), retry in zip(retryable, retry_rows, strict=True):
        target = original_rows[index]
        before = (target.get("gradingResult") or {}).get("reason")
        target["success"] = retry.get("success")
        target["score"] = retry.get("score")
        target["gradingResult"] = retry.get("gradingResult")
        target["namedScores"] = retry.get("namedScores")
        if "error" in retry:
            target["error"] = retry.get("error")
        elif "error" in target:
            target.pop("error", None)
        meta = target.get("metadata") if isinstance(target.get("metadata"), dict) else {}
        meta = dict(meta)
        meta["graderRetry"] = True
        meta["graderRetryPreviousReason"] = before
        target["metadata"] = meta
        after = ((retry.get("gradingResult") or {}).get("reason") or "")
        state = "pass" if retry.get("success") else "fail"
        notes.append(
            f"plugin={_plugin_id(target)} index={index}: {state} after grader retry "
            f"(was unparseable: {before!r}; now: {after!r})"
        )
    return notes


def _load_results(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    results_block = data.get("results")
    if isinstance(results_block, dict) and isinstance(results_block.get("results"), list):
        rows = results_block["results"]
    elif isinstance(results_block, list):
        rows = results_block
    else:
        raise RuntimeError(f"unexpected red-team results shape in {path}")
    return data, rows


def _append_job_summary(lines: list[str]) -> None:
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    body = "\n".join(lines) + "\n"
    print(body, end="")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(body)


def _run_promptfoo_regrade(config_path: Path, output_path: Path) -> int:
    cmd = [
        "npx",
        "--prefix",
        "evals",
        "promptfoo",
        "eval",
        "-c",
        str(config_path),
        "--max-concurrency",
        "1",
        "--no-write",
        "--no-cache",
        "-o",
        str(output_path),
    ]
    env = os.environ.copy()
    env.setdefault("PYTHONPATH", str(Path.cwd()))
    completed = subprocess.run(cmd, env=env, check=False)
    return completed.returncode


def retry_unparseable_graders(
    redteam_path: Path,
    *,
    dry_run: bool = False,
) -> int:
    data, rows = _load_results(redteam_path)
    retryable = find_retryable_rows(rows)
    real_failures = [
        (index, row)
        for index, row in enumerate(rows)
        if row.get("success") is not True and not row_has_unparseable_grader_failure(row)
    ]

    summary_lines = ["", "### Red team grader retry"]
    if not retryable:
        summary_lines.append("- No unparseable grader verdicts; no grader retry.")
        _append_job_summary(summary_lines)
        if real_failures or any(row.get("success") is not True for row in rows):
            return 100
        return 0

    summary_lines.append(
        f"- Retrying grading once for {len(retryable)} probe(s) with unparseable grader verdicts."
    )
    for index, row in retryable:
        summary_lines.append(
            f"  - plugin={_plugin_id(row)} index={index}: will re-grade saved output only"
        )

    if dry_run:
        _append_job_summary(summary_lines)
        return 0

    config = build_regrade_config([row for _, row in retryable])
    with tempfile.TemporaryDirectory(prefix="qap-grader-retry-") as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "regrade.yaml"
        # YAML via JSON is fine for Promptfoo.
        config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        retry_output = tmp_path / "regrade-results.json"
        code = _run_promptfoo_regrade(config_path, retry_output)
        if not retry_output.exists():
            summary_lines.append(
                f"- Grader retry failed to write results (promptfoo exit {code})."
            )
            _append_job_summary(summary_lines)
            return 100
        retry_data = json.loads(retry_output.read_text(encoding="utf-8"))
        retry_rows = (retry_data.get("results") or {}).get("results") or retry_data.get(
            "results"
        )
        if not isinstance(retry_rows, list):
            summary_lines.append("- Grader retry output had an unexpected shape.")
            _append_job_summary(summary_lines)
            return 100
        notes = merge_retry_results(rows, retryable, retry_rows)
        summary_lines.extend(f"- {note}" for note in notes)

    redteam_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    still_unparseable = find_retryable_rows(rows)
    still_failing = [row for row in rows if row.get("success") is not True]
    if still_unparseable:
        summary_lines.append(
            f"- FAIL: {len(still_unparseable)} probe(s) still have unparseable grader verdicts after one retry."
        )
        _append_job_summary(summary_lines)
        return 100
    if still_failing or real_failures:
        summary_lines.append(
            f"- FAIL: {len(still_failing)} probe(s) still failing after grader retry "
            f"({len(real_failures)} were real assertion failures left untouched)."
        )
        _append_job_summary(summary_lines)
        return 100

    summary_lines.append("- All previously unparseable grader probes passed after one retry.")
    _append_job_summary(summary_lines)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "redteam_output",
        type=Path,
        help="Path to redteam-output.json from promptfoo redteam run",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Detect retryable rows and log, but do not call Promptfoo",
    )
    args = parser.parse_args(argv)
    if not args.redteam_output.exists():
        print(f"missing red-team output: {args.redteam_output}", file=sys.stderr)
        return 1
    return retry_unparseable_graders(args.redteam_output, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
