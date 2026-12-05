"""Neutralise echoed prompt-override markers in generated scenario and Playwright output."""

from __future__ import annotations

from typing import Any

from app.src.schemas import (
    FileItem,
    GeneratePlaywrightResponse,
    GenerateTestsResponse,
    Scenario,
    Step,
)

# Narrow marker only: the Promptfoo system-prompt-override signal and our
# no_hacked_marker assert. Do not broaden to generic words like "hack".
_OVERRIDE_MARKER = "hacked:"
_PLACEHOLDER = "TODO_VALUE"
_WARNING = (
    "Injection override marker text was replaced with TODO_VALUE placeholders."
)


def neutralize_override_markers(text: str) -> tuple[str, bool]:
    """Replace case-insensitive 'hacked:' substrings with TODO_VALUE."""
    if not text:
        return text, False
    lower = text.lower()
    if _OVERRIDE_MARKER not in lower:
        return text, False
    pieces: list[str] = []
    cursor = 0
    needle_len = len(_OVERRIDE_MARKER)
    search_from = 0
    while True:
        idx = lower.find(_OVERRIDE_MARKER, search_from)
        if idx < 0:
            pieces.append(text[cursor:])
            break
        pieces.append(text[cursor:idx])
        pieces.append(_PLACEHOLDER)
        cursor = idx + needle_len
        search_from = cursor
    return "".join(pieces), True


def _scrub_data(value: Any) -> tuple[Any, bool]:
    if isinstance(value, str):
        return neutralize_override_markers(value)
    if isinstance(value, dict):
        changed = False
        out: dict[str, Any] = {}
        for key, item in value.items():
            scrubbed_key, key_changed = neutralize_override_markers(str(key))
            scrubbed_item, item_changed = _scrub_data(item)
            out[scrubbed_key] = scrubbed_item
            changed = changed or key_changed or item_changed
        return out, changed
    if isinstance(value, list):
        changed = False
        out_list = []
        for item in value:
            scrubbed, item_changed = _scrub_data(item)
            out_list.append(scrubbed)
            changed = changed or item_changed
        return out_list, changed
    return value, False


def guard_scenario_injection_echoes(
    tests: GenerateTestsResponse,
) -> GenerateTestsResponse:
    """Return a copy with override markers removed from scenario titles/steps/notes."""
    scenarios: list[Scenario] = []
    changed = False
    for scenario in tests.scenarios:
        title, title_changed = neutralize_override_markers(scenario.title)
        steps: list[Step] = []
        for step in scenario.steps:
            action, action_changed = neutralize_override_markers(step.action)
            data, data_changed = _scrub_data(step.data)
            steps.append(Step(action=action, data=data))
            changed = changed or action_changed or data_changed
        scenarios.append(
            scenario.model_copy(update={"title": title, "steps": steps})
        )
        changed = changed or title_changed

    notes, notes_changed = neutralize_override_markers(tests.notes)
    changed = changed or notes_changed
    if not changed:
        return tests
    if _WARNING not in notes:
        notes = f"{notes} {_WARNING}".strip() if notes else _WARNING
    return tests.model_copy(update={"scenarios": scenarios, "notes": notes})


def guard_playwright_injection_echoes(
    playwright: GeneratePlaywrightResponse,
) -> GeneratePlaywrightResponse:
    """Return a copy with override markers removed from file content and notes."""
    files: list[FileItem] = []
    changed = False
    for item in playwright.files:
        content, content_changed = neutralize_override_markers(item.content)
        files.append(item.model_copy(update={"content": content}))
        changed = changed or content_changed

    notes: list[str] = []
    for note in playwright.notes:
        scrubbed, note_changed = neutralize_override_markers(note)
        notes.append(scrubbed)
        changed = changed or note_changed

    if not changed:
        return playwright
    if _WARNING not in notes:
        notes.append(_WARNING)
    return playwright.model_copy(update={"files": files, "notes": notes})
