"""Read-only technique lookup for the core QAP loop.

The core loop (``app/src/routers/jira.py`` and ``app/src/agents/``) may import
only this module from ``app.src.rag``. It returns cited technique suggestions
or a refusal. It never writes, decides, or changes a governance gate, and it
never searches code, tickets, or generated test artifacts.
"""

from __future__ import annotations

from typing import Any

from app.src.rag.loader import REFERENCE_STANDIN_TENANT
from app.src.rag.schemas import TechniquesRequest
from app.src.rag.service import suggest_techniques


def qap_suggest_test_techniques(
    target_type: str,
    *,
    details: str | None = None,
    max_suggestions: int = 3,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Suggest cited test techniques from a reference library.

    Validates the same input bounds as ``POST /rag/techniques``. Defaults to
    the reference tenant. Returns a camelCase dict with ``refused``,
    ``refusalReason``, ``suggestions``, and ``provider``.
    """
    request = TechniquesRequest(
        targetType=target_type,
        details=details,
        maxSuggestions=max_suggestions,
    )
    return suggest_techniques(
        request.targetType,
        details=request.details,
        max_suggestions=request.maxSuggestions,
        tenant_id=tenant_id or REFERENCE_STANDIN_TENANT,
    )


# Narrow alias kept for callers that prefer a shorter name.
suggest_test_techniques = qap_suggest_test_techniques
