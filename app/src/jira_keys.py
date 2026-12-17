"""Shared Jira issue/project key validation and safe URL encoding."""

from __future__ import annotations

import re
from urllib.parse import quote

JIRA_ISSUE_KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
JIRA_PROJECT_KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9]+$")


def require_issue_key(issue_key: str) -> str:
    normalized = (issue_key or "").strip()
    if not JIRA_ISSUE_KEY_PATTERN.fullmatch(normalized):
        raise ValueError(
            "Invalid Jira issue key. Expected format like PROJ-123 "
            "(uppercase project key, hyphen, digits)."
        )
    return normalized


def require_project_key(project_key: str) -> str:
    normalized = (project_key or "").strip()
    if not JIRA_PROJECT_KEY_PATTERN.fullmatch(normalized):
        raise ValueError(
            "Invalid Jira project key. Expected an uppercase alphanumeric key like PROJ."
        )
    return normalized


def encode_issue_key(issue_key: str) -> str:
    """Validate then percent-encode an issue key for safe URL path interpolation."""
    return quote(require_issue_key(issue_key), safe="")
