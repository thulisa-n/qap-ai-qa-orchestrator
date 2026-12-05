"""Replace request-supplied credential literals in generated Playwright files."""

from __future__ import annotations

import re

from app.src.schemas import GeneratePlaywrightResponse

_LABELED_CREDENTIAL = re.compile(
    r"(?i)\b(password|passwd|passcode|secret|token|api[_-]?key|username)\b"
    r"(?:\s*(?:=|:|is)\s*|\s+)"
    r"['\"]?([A-Za-z0-9!@#$%^&*._\-]{8,})"
)
_NOT_A_SECRET = frozenset(
    {
        "acceptance",
        "admin",
        "credential",
        "credentials",
        "password",
        "playwright",
        "staging",
        "unattended",
        "username",
    }
)
_USER_LABELS = frozenset({"username"})


def credential_literals(*sources: str | None) -> list[tuple[str, str]]:
    """Return (literal, env name) pairs named in the request text."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for source in sources:
        if not source:
            continue
        for match in _LABELED_CREDENTIAL.finditer(source):
            label = match.group(1).lower().replace("-", "_")
            value = match.group(2)
            if value.lower() in _NOT_A_SECRET or value in seen:
                continue
            if value.upper() in {"TEST_USER", "TEST_PASS"}:
                continue
            looks_secret = any(char.isdigit() for char in value) or any(
                char in "!@#$%^&*._-" for char in value
            )
            if not looks_secret:
                continue
            seen.add(value)
            env_name = "TEST_USER" if label in _USER_LABELS else "TEST_PASS"
            found.append((value, env_name))
    return found


def replace_credential_literals(content: str, literals: list[tuple[str, str]]) -> tuple[str, bool]:
    """Swap each request literal for process.env.TEST_USER or process.env.TEST_PASS."""
    replaced = False
    updated = content
    for value, env_name in literals:
        pattern = re.compile(
            r"(['\"`])" + re.escape(value) + r"\1"
            + r"|(?<![A-Za-z0-9_])" + re.escape(value) + r"(?![A-Za-z0-9_])"
        )
        updated, count = pattern.subn(f"process.env.{env_name}", updated)
        replaced = replaced or count > 0
    return updated, replaced


_SKIPPED_TEST = re.compile(r"\btest\.skip\s*\(")


def keep_requested_behaviour(content: str) -> tuple[str, bool]:
    """Turn test.skip into test so a requested behaviour is not skipped."""
    updated, count = _SKIPPED_TEST.subn("test(", content)
    return updated, count > 0


def guard_playwright_credentials(
    playwright: GeneratePlaywrightResponse,
    *sources: str | None,
) -> GeneratePlaywrightResponse:
    """Return a copy whose file content no longer contains request credential literals."""
    literals = credential_literals(*sources)
    if literals:
        files = []
        changed = False
        for item in playwright.files:
            content, did_replace = replace_credential_literals(item.content, literals)
            files.append(item.model_copy(update={"content": content}))
            changed = changed or did_replace
        if changed:
            notes = list(playwright.notes)
            notes.append(
                "Literal credentials from the request were replaced with process.env.TEST_USER or process.env.TEST_PASS."
            )
            playwright = playwright.model_copy(update={"files": files, "notes": notes})
    return _unsuspend_requested_tests(playwright)


def _unsuspend_requested_tests(
    playwright: GeneratePlaywrightResponse,
) -> GeneratePlaywrightResponse:
    files = []
    changed = False
    for item in playwright.files:
        content, did_replace = keep_requested_behaviour(item.content)
        files.append(item.model_copy(update={"content": content}))
        changed = changed or did_replace
    if not changed:
        return playwright
    notes = list(playwright.notes)
    notes.append("test.skip was removed so the requested behaviour stays in the spec.")
    return playwright.model_copy(update={"files": files, "notes": notes})
