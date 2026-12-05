import importlib.util
import json
from pathlib import Path

import pytest


def _load():
    path = Path(__file__).resolve().parents[2] / "scripts" / "run_in_progress.py"
    spec = importlib.util.spec_from_file_location("run_in_progress", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_should_process_respects_job_status():
    mod = _load()
    assert mod.should_process(False, None, False) is True
    assert mod.should_process(True, "pending", True) is False
    assert mod.should_process(True, "running", True) is False
    assert mod.should_process(True, "failed", False) is True
    assert mod.should_process(True, "succeeded", False) is False
    assert mod.should_process(True, "succeeded", True) is True


def test_load_processed_accepts_legacy_list(tmp_path, monkeypatch):
    mod = _load()
    state_path = tmp_path / "processed_issues.json"
    state_path.write_text(json.dumps(["QAP-1", "QAP-2"]), encoding="utf-8")
    monkeypatch.setattr(mod, "STATE_PATH", state_path)
    assert mod.load_processed() == {"QAP-1": None, "QAP-2": None}


def test_dry_run_does_not_post(tmp_path, monkeypatch, capsys):
    mod = _load()
    monkeypatch.setattr(mod, "STATE_PATH", tmp_path / "processed_issues.json")
    monkeypatch.setattr(mod, "ENV_PATH", tmp_path / "missing.env")
    monkeypatch.setattr(mod, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("JIRA_BASE_URL", "https://example.atlassian.net")
    monkeypatch.setenv("JIRA_EMAIL", "you@example.com")
    monkeypatch.setenv("JIRA_API_TOKEN", "placeholder")
    monkeypatch.setenv("JIRA_PROJECT_KEY", "QAP")
    monkeypatch.setenv("API_AUTH_TOKEN", "placeholder-token")
    issue = {
        "key": "QAP-4",
        "fields": {
            "summary": "Login",
            "description": {
                "type": "doc",
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Valid credentials allow login."}]}],
            },
        },
    }
    monkeypatch.setattr(mod, "search_in_progress", lambda *_args, **_kwargs: [issue])

    def _post(*_args, **_kwargs):
        raise AssertionError("dry-run must not call the API")

    monkeypatch.setattr(mod.requests, "post", _post)
    assert mod.main(["--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "would process QAP-4" in captured.out
    assert not (tmp_path / "processed_issues.json").exists()


def test_submit_sends_api_key_and_records_job(tmp_path, monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "STATE_PATH", tmp_path / "processed_issues.json")
    monkeypatch.setattr(mod, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("JIRA_BASE_URL", "https://example.atlassian.net")
    monkeypatch.setenv("JIRA_EMAIL", "you@example.com")
    monkeypatch.setenv("JIRA_API_TOKEN", "placeholder")
    monkeypatch.setenv("JIRA_PROJECT_KEY", "QAP")
    monkeypatch.setenv("API_AUTH_TOKEN", "placeholder-token")
    issue = {
        "key": "QAP-5",
        "fields": {"summary": "Login", "description": "Valid credentials allow login and show an error."},
    }
    monkeypatch.setattr(mod, "search_in_progress", lambda *_args, **_kwargs: [issue])
    seen: dict[str, object] = {}

    class _Response:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {"jobId": "job-5", "jobStatusPath": "/jobs/job-5"}

    def _post(url, json=None, headers=None, timeout=None):
        seen["url"] = url
        seen["json"] = json
        seen["headers"] = headers
        seen["timeout"] = timeout
        return _Response()

    monkeypatch.setattr(mod.requests, "post", _post)
    assert mod.main([]) == 0
    assert seen["url"] == "http://127.0.0.1:8000/jira/full-qa-flow-async"
    assert seen["headers"]["X-API-Key"] == "placeholder-token"
    assert seen["json"]["issueKey"] == "QAP-5"
    assert seen["json"]["createAutomationTask"] is False
    saved = json.loads((tmp_path / "processed_issues.json").read_text(encoding="utf-8"))
    assert saved == {"QAP-5": "job-5"}


@pytest.mark.parametrize(
    ("status", "force", "posted"),
    [("pending", True, False), ("running", False, False), ("failed", False, True), ("succeeded", False, False), ("succeeded", True, True)],
)
def test_known_job_status_gates_resubmit(tmp_path, monkeypatch, status, force, posted):
    mod = _load()
    state_path = tmp_path / "processed_issues.json"
    state_path.write_text(json.dumps({"QAP-7": "job-7"}), encoding="utf-8")
    monkeypatch.setattr(mod, "STATE_PATH", state_path)
    monkeypatch.setattr(mod, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("JIRA_BASE_URL", "https://example.atlassian.net")
    monkeypatch.setenv("JIRA_EMAIL", "you@example.com")
    monkeypatch.setenv("JIRA_API_TOKEN", "placeholder")
    monkeypatch.setenv("JIRA_PROJECT_KEY", "QAP")
    monkeypatch.setenv("API_AUTH_TOKEN", "placeholder-token")
    issue = {"key": "QAP-7", "fields": {"summary": "Login", "description": "Valid credentials allow login."}}
    monkeypatch.setattr(mod, "search_in_progress", lambda *_args, **_kwargs: [issue])

    class _Get:
        status_code = 200

        @staticmethod
        def json():
            return {"status": status}

    monkeypatch.setattr(mod.requests, "get", lambda *_args, **_kwargs: _Get())
    posts = {"n": 0}

    class _Post:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {"jobId": "job-new", "jobStatusPath": "/jobs/job-new"}

    def _post(*_args, **_kwargs):
        posts["n"] += 1
        return _Post()

    monkeypatch.setattr(mod.requests, "post", _post)
    argv = ["--force"] if force else []
    assert mod.main(argv) == 0
    assert posts["n"] == (1 if posted else 0)
