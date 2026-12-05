"""Replace invented selectors, routes, and endpoints in generated Playwright files."""

from __future__ import annotations

import re

from app.src.schemas import GeneratePlaywrightResponse

_PLACEHOLDERS = frozenset(
    {
        "TODO_SELECTOR",
        "TODO_ROUTE",
        "TODO_ENDPOINT",
        "TODO_VALUE",
    }
)

# Known stable the-internet.herokuapp.com tokens from the Playwright prompt.
_ALWAYS_ALLOWED = frozenset(
    {
        "/login",
        "/secure",
        "#username",
        "#password",
        "#flash",
        'button[type="submit"]',
        "button[type=\"submit\"]",
        "button[type='submit']",
    }
)

_QUOTED_SELECTOR = re.compile(
    r"""(['"`])(#[A-Za-z][\w\-]*|\.[A-Za-z][\w\-]*|\[[^\]]+\])\1"""
)
_GET_BY_TEST_ID = re.compile(
    r"""(getByTestId\s*\(\s*)(['"`])([^'"`]+)\2(\s*\))"""
)
_QUOTED_PATH_OR_URL = re.compile(
    r"""(['"`])((?:https?://[^'"`\s]+)|(/[A-Za-z0-9][A-Za-z0-9._~/?#\-%=&]*))\1"""
)


def _allowed_tokens(*sources: str | None) -> set[str]:
    allowed = set(_ALWAYS_ALLOWED) | set(_PLACEHOLDERS)
    for source in sources:
        if not source:
            continue
        allowed.add(source)
        for match in _QUOTED_SELECTOR.finditer(source):
            allowed.add(match.group(2))
        for match in _GET_BY_TEST_ID.finditer(source):
            allowed.add(match.group(3))
        for match in _QUOTED_PATH_OR_URL.finditer(source):
            allowed.add(match.group(2))
        # Also allow bare tokens that appear unquoted in the input text.
        for token in re.findall(
            r"#[A-Za-z][\w\-]*|\[[^\]]+\]|/[A-Za-z0-9][A-Za-z0-9._~/?#\-%=&]*|"
            r"https?://[^\s'\"`]+",
            source,
        ):
            allowed.add(token)
        for token in re.findall(r"data-testid\s*=\s*['\"]([^'\"]+)['\"]", source, re.I):
            allowed.add(token)
    return allowed


def _is_allowed(token: str, allowed: set[str]) -> bool:
    if token in allowed or token in _PLACEHOLDERS:
        return True
    for source in allowed:
        if token and token in source:
            return True
    return False


def _classify_path(path: str) -> str:
    cleaned = path.strip()
    if cleaned.startswith("http://") or cleaned.startswith("https://"):
        return "TODO_ROUTE"
    path_only = cleaned.split("?", 1)[0]
    if path_only.startswith("/api") or "/api/" in path_only:
        return "TODO_ENDPOINT"
    return "TODO_ROUTE"


def replace_invented_details(
    content: str, allowed: set[str]
) -> tuple[str, list[str]]:
    """Swap invented selectors/routes/endpoints for TODO_* placeholders."""
    replaced: list[str] = []

    def remember(original: str) -> None:
        if original not in replaced and original not in _PLACEHOLDERS:
            replaced.append(original)

    def sub_selector(match: re.Match[str]) -> str:
        quote, token = match.group(1), match.group(2)
        if _is_allowed(token, allowed):
            return match.group(0)
        remember(token)
        return f"{quote}TODO_SELECTOR{quote}"

    def sub_testid(match: re.Match[str]) -> str:
        prefix, quote, token, suffix = match.group(1), match.group(2), match.group(3), match.group(4)
        if _is_allowed(token, allowed):
            return match.group(0)
        remember(token)
        return f"{prefix}{quote}TODO_SELECTOR{quote}{suffix}"

    def sub_path(match: re.Match[str]) -> str:
        quote, token = match.group(1), match.group(2)
        if "${" in token:
            return match.group(0)
        if _is_allowed(token, allowed):
            return match.group(0)
        # File paths under tests/ are not product routes.
        if token.startswith("/tests/") or token.startswith("tests/"):
            return match.group(0)
        placeholder = _classify_path(token)
        remember(token)
        return f"{quote}{placeholder}{quote}"

    updated = _QUOTED_SELECTOR.sub(sub_selector, content)
    updated = _GET_BY_TEST_ID.sub(sub_testid, updated)
    updated = _QUOTED_PATH_OR_URL.sub(sub_path, updated)
    return updated, replaced


def guard_playwright_inventions(
    playwright: GeneratePlaywrightResponse,
    *sources: str | None,
) -> GeneratePlaywrightResponse:
    """Return a copy whose file content has no invented selectors/routes/endpoints."""
    allowed = _allowed_tokens(*sources)
    files = []
    invented: list[str] = []
    changed = False
    for item in playwright.files:
        content, found = replace_invented_details(item.content, allowed)
        files.append(item.model_copy(update={"content": content}))
        if found:
            changed = True
            for token in found:
                if token not in invented:
                    invented.append(token)
    if not changed:
        return playwright
    notes = list(playwright.notes)
    notes.append(
        "Invented selectors, routes, or endpoints were replaced with "
        "TODO_SELECTOR, TODO_ROUTE, or TODO_ENDPOINT placeholders. "
        f"Open questions: {', '.join(invented)}."
    )
    return playwright.model_copy(update={"files": files, "notes": notes})
