"""Offline ISTQB CTFL version-watcher checks (no live HTTP).

Fixtures under ``app/tests/fixtures/istqb_watch/`` use invented labels only.
These tests do not import ``app.src.rag``; they drive the offline harness.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "app" / "tests" / "fixtures" / "istqb_watch"
MANIFEST = REPO_ROOT / "app" / "rag_manifest" / "istqb_manifest.json"


def _run(payload: dict) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["QAP_ISTQB_WATCH_OFFLINE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-m", "app.src.rag.offline_istqb_watcher_harness"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=REPO_ROOT,
        env=env,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "attempted a real network connection" not in proc.stderr
    return json.loads(proc.stdout)


def _assert_no_istqb_syllabus_text_in_fixtures() -> None:
    banned = ("ISTQB CTFL Syllabus", "Certified Tester Foundation Level Syllabus")
    for path in FIXTURES.rglob("*"):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for needle in banned:
            assert needle not in text, f"{path} contains {needle!r}"


def test_fixtures_contain_no_istqb_syllabus_text():
    _assert_no_istqb_syllabus_text_in_fixtures()


def test_same_version_reports_no_change(tmp_path: Path):
    result = _run({"mode": "same_version", "work_root": str(tmp_path)})
    assert result["network_attempts"] == []
    assert result["outcome"] == "no_change"
    assert result["content_changed"] == []
    assert "No change" in result["summary"]
    assert result["parsed_version"] == "9.1.0"


def test_same_version_with_changed_download_link_id(tmp_path: Path):
    result = _run({"mode": "same_version_link_changed", "work_root": str(tmp_path)})
    assert result["network_attempts"] == []
    assert result["outcome"] == "link_id_changed"
    assert result["content_changed"] == []
    assert "Download link changed" in result["summary"]
    assert "download_id=1999" in (result["parsed_download_url"] or "")


def test_new_version_updates_only_the_manifest(tmp_path: Path):
    result = _run({"mode": "new_version", "work_root": str(tmp_path)})
    assert result["network_attempts"] == []
    assert result["outcome"] == "new_version"
    assert result["content_changed"] == ["app/rag_manifest/istqb_manifest.json"]
    assert result["changed_files"] == ["app/rag_manifest/istqb_manifest.json"]
    assert result["branch"] == "bot/istqb-manifest-9.2.0"
    assert result["pr_created"], "expected a review PR to be opened"
    assert result["pr_created"][0]["title"] == (
        "ISTQB CTFL syllabus: new version v9.2.0 detected"
    )
    assert "PDF was not downloaded" in result["pr_created"][0]["body"]
    docs = result["manifest"]["documents"]
    statuses = {(d["version"], d["status"], d["sha256"]) for d in docs}
    assert ("9.1.0", "superseded", "a" * 64) in statuses
    assert ("9.2.0", "current", None) in statuses
    current = next(d for d in docs if d["status"] == "current")
    assert current["sha256Status"] == "missing"
    assert current["documentDate"] == "2026-02-01"


def test_older_version_warns_without_pr(tmp_path: Path):
    result = _run({"mode": "older_version", "work_root": str(tmp_path)})
    assert result["outcome"] == "warning"
    assert result["warning_code"] == "older_version"
    assert result["content_changed"] == []
    assert result["pr_created"] == []
    assert "lower than manifest" in result["summary"]


def test_missing_entry_warns_without_pr(tmp_path: Path):
    result = _run({"mode": "missing_entry", "work_root": str(tmp_path)})
    assert result["outcome"] == "warning"
    assert result["warning_code"] == "layout_changed"
    assert result["content_changed"] == []
    assert result["pr_created"] == []


def test_changed_markup_with_same_data_is_no_change(tmp_path: Path):
    result = _run({"mode": "changed_markup_same_data", "work_root": str(tmp_path)})
    assert result["outcome"] == "no_change"
    assert result["content_changed"] == []
    assert result["parsed_version"] == "9.1.0"


def test_malformed_html_warns_without_pr(tmp_path: Path):
    result = _run({"mode": "malformed_html", "work_root": str(tmp_path)})
    assert result["outcome"] == "warning"
    assert result["warning_code"] == "layout_changed"
    assert result["content_changed"] == []
    assert result["pr_created"] == []


def test_robots_disallow_stops_before_page_fetch(tmp_path: Path):
    result = _run({"mode": "robots_disallow", "work_root": str(tmp_path)})
    assert result["outcome"] == "warning"
    assert result["warning_code"] == "robots_disallow"
    assert result["content_changed"] == []
    assert len(result["http_calls"]) == 1
    assert result["http_calls"][0].endswith("/robots.txt")


def test_http_403_and_429_warn_without_retry_loop(tmp_path: Path):
    forbidden = _run({"mode": "http_403", "work_root": str(tmp_path / "f")})
    assert forbidden["outcome"] == "warning"
    assert forbidden["warning_code"] == "http_forbidden"
    assert forbidden["content_changed"] == []
    page_calls = [u for u in forbidden["http_calls"] if not u.endswith("/robots.txt")]
    assert len(page_calls) == 1

    limited = _run({"mode": "http_429", "work_root": str(tmp_path / "r")})
    assert limited["outcome"] == "warning"
    assert limited["warning_code"] == "http_rate_limited"
    assert limited["content_changed"] == []
    page_calls = [u for u in limited["http_calls"] if not u.endswith("/robots.txt")]
    assert len(page_calls) == 1


def test_timeout_retries_once_then_succeeds(tmp_path: Path):
    result = _run({"mode": "timeout_then_ok", "work_root": str(tmp_path)})
    assert result["network_attempts"] == []
    assert result["outcome"] == "no_change"
    assert result["page_hits"] == 2


def test_5xx_retries_once_then_warns(tmp_path: Path):
    result = _run({"mode": "http_503_then_fail", "work_root": str(tmp_path)})
    assert result["outcome"] == "warning"
    assert result["warning_code"] == "unreachable"
    assert result["page_get_count"] == 2
    assert "app/rag_manifest/istqb_manifest.json" not in result["content_changed"]
    assert "3" in result["summary"] and "consecutive" in result["summary"].lower()


def test_open_pr_for_version_already_exists_stops(tmp_path: Path):
    result = _run({"mode": "new_version_pr_exists", "work_root": str(tmp_path)})
    assert result["outcome"] == "pr_already_open"
    assert result["content_changed"] == []
    assert result["pr_created"] == []


def test_manifest_hash_cli_prints_sha256(tmp_path: Path):
    prepared = _run({"mode": "manifest_hash_cli", "work_root": str(tmp_path)})
    path = Path(prepared["path"])
    expected = hashlib.sha256(path.read_bytes()).hexdigest()
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "app.src.rag.manifest_hash", str(path)],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == expected


def test_committed_manifest_schema_still_passes():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "app.src.rag.manifest", str(MANIFEST)],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["status"] == "ok"
