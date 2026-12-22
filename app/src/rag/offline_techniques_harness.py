"""JSON stdin harness for offline technique-suggestion tests.

``app/tests`` must not import ``app.src.rag``. Tests drive this module with
``python -m app.src.rag.offline_techniques_harness``.
"""

from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path
from typing import Any


class NetworkGuard:
    """Fail if a real network connection is attempted."""

    def __init__(self) -> None:
        self.attempts: list[str] = []
        self._real_connect = socket.socket.connect

    def __enter__(self) -> NetworkGuard:
        guard = self

        def blocked(sock: socket.socket, address: Any) -> None:
            guard.attempts.append(repr(address))
            raise AssertionError(
                f"offline techniques harness attempted a real network connection: {address!r}"
            )

        socket.socket.connect = blocked  # type: ignore[method-assign]
        return self

    def __exit__(self, *args: Any) -> None:
        socket.socket.connect = self._real_connect  # type: ignore[method-assign]


def _prepare(payload: dict[str, Any]) -> Path:
    work_root = Path(payload["work_root"])
    work_root.mkdir(parents=True, exist_ok=True)
    os.environ["QAP_RAG_OFFLINE"] = "1"
    os.environ["QAP_RAG_INDEX_ROOT"] = str(work_root.resolve())
    os.environ.pop("GEMINI_API_KEY", None)
    os.environ.pop("GOOGLE_API_KEY", None)
    return work_root


def _seed() -> dict[str, Any]:
    from app.src.rag.service import seed_reference_standin

    return seed_reference_standin(tenant_id="istqb-reference")


def mode_covered_target(payload: dict[str, Any]) -> dict[str, Any]:
    with NetworkGuard() as guard:
        _prepare(payload)
        seed = _seed()
        from app.src.rag.service import suggest_techniques

        result = suggest_techniques(
            payload.get(
                "targetType",
                "booking form with price bands and date limits",
            ),
            details=payload.get("details"),
            max_suggestions=int(payload.get("maxSuggestions", 3)),
            tenant_id="istqb-reference",
        )
        return {
            "seed": seed,
            "result": result,
            "network_attempts": guard.attempts,
        }


def mode_uncovered_target(payload: dict[str, Any]) -> dict[str, Any]:
    with NetworkGuard() as guard:
        _prepare(payload)
        _seed()
        from app.src.rag.service import suggest_techniques

        result = suggest_techniques(
            payload.get("targetType", "hardware burn-in for radio firmware"),
            details=payload.get("details", "marketing copy review for ads"),
            max_suggestions=int(payload.get("maxSuggestions", 3)),
            tenant_id="istqb-reference",
        )
        return {"result": result, "network_attempts": guard.attempts}


def mode_forged_citations(payload: dict[str, Any]) -> dict[str, Any]:
    """Force a model reply with forged chunk ids and expect refusal."""
    with NetworkGuard() as guard:
        _prepare(payload)
        _seed()
        from langchain_core.messages import AIMessage

        from app.src.rag.graph import run_technique_suggest
        from app.src.rag.providers import build_chat
        from app.src.rag.service import build_store
        from app.src.rag.techniques import build_technique_question

        class ForgedChat:
            def invoke(self, messages, **kwargs):  # noqa: ANN001
                return AIMessage(
                    content=json.dumps(
                        {
                            "answerable": True,
                            "suggestions": [
                                {
                                    "technique": "Invented technique",
                                    "whyRelevant": "Forged citation must refuse.",
                                    "claims": [
                                        {
                                            "chunk_id": "not-a-real-chunk-id-zzzz",
                                            "quote": "this quote is not in any chunk",
                                        }
                                    ],
                                }
                            ],
                        }
                    )
                )

        store = build_store("istqb-reference")
        try:
            stub = ForgedChat()
            chat = build_chat(
                "licensed_reference",
                gemini_factory=lambda _m: stub,
                ollama_factory=lambda _m: stub,
            )
            result = run_technique_suggest(
                payload.get("targetType", "booking form with price bands"),
                details=None,
                tenant_id="istqb-reference",
                max_suggestions=3,
                store_factory=lambda _tid, _store=store: _store,
                chat_override=chat,
                embedder_id=store.embedder_id,
            ).to_dict()
        finally:
            store.close()
        return {
            "result": result,
            "network_attempts": guard.attempts,
            "question": build_technique_question(
                payload.get("targetType", "booking form with price bands"), None
            ),
        }


def mode_non_reference_tenant(payload: dict[str, Any]) -> dict[str, Any]:
    with NetworkGuard() as guard:
        _prepare(payload)
        from app.src.rag.service import RagServiceError, suggest_techniques

        try:
            suggest_techniques(
                "booking form with price bands",
                tenant_id=payload.get("tenant_id", "default"),
            )
            status = None
            message = ""
            refused = False
        except RagServiceError as exc:
            status = exc.status_code
            message = exc.message
            refused = True
        return {
            "refused": refused,
            "status_code": status,
            "message": message,
            "network_attempts": guard.attempts,
        }


def mode_reference_lookup(payload: dict[str, Any]) -> dict[str, Any]:
    with NetworkGuard() as guard:
        _prepare(payload)
        _seed()
        from app.src.rag.reference_lookup import qap_suggest_test_techniques

        result = qap_suggest_test_techniques(
            payload.get(
                "targetType",
                "booking form with price bands and date limits",
            ),
            details=payload.get("details"),
            max_suggestions=int(payload.get("maxSuggestions", 3)),
            tenant_id="istqb-reference",
        )
        return {"result": result, "network_attempts": guard.attempts}


def main() -> None:
    payload = json.load(sys.stdin)
    mode = payload.get("mode")
    handlers = {
        "covered_target": mode_covered_target,
        "uncovered_target": mode_uncovered_target,
        "forged_citations": mode_forged_citations,
        "non_reference_tenant": mode_non_reference_tenant,
        "reference_lookup": mode_reference_lookup,
    }
    if mode not in handlers:
        raise SystemExit(f"Unknown mode: {mode}")
    json.dump(handlers[mode](payload), sys.stdout)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
