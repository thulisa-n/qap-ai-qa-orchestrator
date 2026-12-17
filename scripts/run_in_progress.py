"""Poll Jira for issues in "In Progress" and call the local QAP API.

Jira is read from here. QAP is called on 127.0.0.1, so Jira does not need a
public URL. Credentials come from app/.env. Nothing secret is hardcoded.

    python scripts/run_in_progress.py --dry-run
    python scripts/run_in_progress.py
    python scripts/run_in_progress.py --issue QAP-1
    python scripts/run_in_progress.py --force

Accepted keys and job ids are stored in app/.data/processed_issues.json.
Pending and running jobs are not submitted again. Failed jobs are retried.
Succeeded jobs are skipped unless --force is set.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.src.jira_keys import encode_issue_key, require_issue_key, require_project_key


ENV_PATH = ROOT_DIR / "app" / ".env"
STATE_PATH = ROOT_DIR / "app" / ".data" / "processed_issues.json"
DEFAULT_LOCAL_URL = "http://127.0.0.1:8000"
IN_FLIGHT_STATUSES = {"pending", "running"}


def adf_to_text(node: Any) -> str:
    """Flatten an Atlassian Document Format tree into plain text."""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ""
    if node.get("type") == "text":
        return str(node.get("text") or "")
    parts = [adf_to_text(child) for child in node.get("content") or []]
    separator = "\n" if node.get("type") in {"paragraph", "listItem", "heading"} else ""
    return separator.join(part for part in parts if part).strip()


def load_processed() -> dict[str, str | None]:
    """Return {issueKey: jobId}. A legacy list of keys is accepted."""
    if not STATE_PATH.exists():
        return {}
    data = json.loads(STATE_PATH.read_text(encoding="utf-8") or "{}")
    if isinstance(data, list):
        return {str(key): None for key in data}
    if not isinstance(data, dict):
        return {}
    return {str(key): (None if value is None else str(value)) for key, value in data.items()}


def save_processed(state: dict[str, str | None]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(dict(sorted(state.items())), indent=2), encoding="utf-8")


def get_job_status(local_url: str, headers: dict[str, str], job_id: str | None) -> str | None:
    if not job_id:
        return None
    try:
        response = requests.get(f"{local_url}/jobs/{job_id}", headers=headers, timeout=15)
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    status = response.json().get("status")
    return str(status) if status else None


def should_process(known: bool, job_status: str | None, force: bool) -> bool:
    if not known:
        return True
    if job_status in IN_FLIGHT_STATUSES:
        return False
    if job_status == "failed":
        return True
    return force


def search_in_progress(base: str, auth: tuple[str, str], project_key: str) -> list[dict[str, Any]]:
    safe_project = require_project_key(project_key)
    # Validated project key only — never interpolate untrusted input into JQL.
    jql = f'project = "{safe_project}" AND status = "In Progress" ORDER BY updated DESC'
    response = requests.get(
        f"{base}/rest/api/3/search/jql",
        params={"jql": jql, "fields": "summary,description", "maxResults": 20},
        auth=auth,
        headers={"Accept": "application/json"},
        timeout=30,
    )
    response.raise_for_status()
    return response.json().get("issues", [])


def get_issue(base: str, auth: tuple[str, str], issue_key: str) -> dict[str, Any]:
    encoded_key = encode_issue_key(issue_key)
    response = requests.get(
        f"{base}/rest/api/3/issue/{encoded_key}",
        params={"fields": "summary,description"},
        auth=auth,
        headers={"Accept": "application/json"},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def build_payload(issue: dict[str, Any]) -> dict[str, Any]:
    fields = issue.get("fields") or {}
    criteria = adf_to_text(fields.get("description")) or str(fields.get("summary") or "")
    return {
        "issueKey": require_issue_key(issue["key"]),
        "acceptanceCriteria": criteria,
        "context": "Triggered by scripts/run_in_progress.py (local demo)",
        "commentOnJira": True,
        "writePlaywrightFiles": True,
        "createAutomationTask": False,
        "automationIssueType": "Task",
        "automationSummaryPrefix": "Automation: Implement generated Playwright tests",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="List matching issues without calling QAP.")
    parser.add_argument("--issue", help="Process only this issue key.")
    parser.add_argument("--force", action="store_true", help="Re-run issues whose job already succeeded.")
    parser.add_argument("--local-url", default=os.getenv("QAP_LOCAL_URL", DEFAULT_LOCAL_URL))
    args = parser.parse_args(argv)

    load_dotenv(ENV_PATH)
    base = (os.getenv("JIRA_BASE_URL") or "").rstrip("/")
    email = os.getenv("JIRA_EMAIL") or ""
    token = os.getenv("JIRA_API_TOKEN") or ""
    project_key = os.getenv("JIRA_PROJECT_KEY") or ""
    api_key = os.getenv("API_AUTH_TOKEN") or ""
    if not (base and email and token and project_key):
        print("Missing JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN or JIRA_PROJECT_KEY in app/.env")
        return 1
    if not api_key:
        print("API_AUTH_TOKEN is unset. The local API returns 401 when that token is configured.")

    try:
        require_project_key(project_key)
        if args.issue:
            require_issue_key(args.issue)
    except ValueError as exc:
        print(str(exc))
        return 1

    local_url = args.local_url.rstrip("/")
    api_headers = {"X-API-Key": api_key, "Content-Type": "application/json"}
    auth = (email, token)
    if args.issue:
        issues = [get_issue(base, auth, args.issue)]
    else:
        issues = search_in_progress(base, auth, project_key)

    state = load_processed()
    pending: list[dict[str, Any]] = []
    for issue in issues:
        key = issue["key"]
        known = key in state
        status = get_job_status(local_url, api_headers, state.get(key)) if known else None
        if should_process(known, status, args.force):
            pending.append(issue)
        elif status in IN_FLIGHT_STATUSES:
            print(f"  skip {key}: job {state.get(key)} is still {status}")
    print(f"In Progress issues: {len(issues)} | to process: {len(pending)}")

    for issue in pending:
        key = issue["key"]
        summary = (issue.get("fields") or {}).get("summary", "")
        if args.dry_run:
            print(f"  would process {key}: {summary}")
            continue

        payload = build_payload(issue)
        if len(payload["acceptanceCriteria"]) < 10:
            print(f"  skip {key}: description is too short to be acceptance criteria")
            continue

        response = requests.post(
            f"{local_url}/jira/full-qa-flow-async",
            json=payload,
            headers=api_headers,
            timeout=60,
        )
        if response.status_code >= 300:
            print(f"  {key} failed: HTTP {response.status_code} {response.text[:200]}")
            continue
        job = response.json()
        print(f"  {key} accepted, job {job.get('jobId')} (poll {job.get('jobStatusPath')})")
        state[key] = job.get("jobId")
        save_processed(state)

    return 0


if __name__ == "__main__":
    sys.exit(main())
