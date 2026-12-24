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


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    from app.src.rag.offline_harness import _load_jsonl as load_jsonl

    return load_jsonl(path)


def mode_labelled_eval(payload: dict[str, Any]) -> dict[str, Any]:
    """Run every labelled technique question through offline suggest_techniques."""
    with NetworkGuard() as guard:
        _prepare(payload)
        seed = _seed()
        from app.src.rag.service import suggest_techniques

        questions_path = Path(
            payload.get("questions_path")
            or (_repo_root() / "evals" / "rag" / "techniques_questions.jsonl")
        )
        rows = _load_jsonl(questions_path)
        results: list[dict[str, Any]] = []
        for row in rows:
            body = suggest_techniques(
                str(row.get("targetType") or ""),
                details=row.get("details"),
                max_suggestions=int(payload.get("maxSuggestions", 3)),
                tenant_id=str(row.get("tenant") or "istqb-reference"),
            )
            results.append({"id": row.get("id"), "type": row.get("type"), "result": body})
        return {
            "seed": seed,
            "question_count": len(rows),
            "results": results,
            "network_attempts": guard.attempts,
        }


def mode_retrieval_metrics(payload: dict[str, Any]) -> dict[str, Any]:
    """Retrieval floors for covered technique questions over the stand-in corpus."""
    with NetworkGuard() as guard:
        work_root = _prepare(payload)
        _seed()
        from app.src.rag.offline_harness import (
            _ranked_record_ids,
            _recall_at_k,
            _hit_at_k,
            _mrr_at_k,
            _search_ranked,
            _strategy_metrics,
        )
        from app.src.rag.retriever import TenantHybridRetriever
        from app.src.rag.service import build_store
        from app.src.rag.techniques import build_technique_question

        questions_path = Path(
            payload.get("questions_path")
            or (_repo_root() / "evals" / "rag" / "techniques_questions.jsonl")
        )
        k = int(payload.get("k", 10))
        rows = [
            row
            for row in _load_jsonl(questions_path)
            if str(row.get("type") or "") == "covered"
            and (row.get("relevant_record_ids") or [])
        ]
        store = build_store("istqb-reference")
        try:
            retriever = TenantHybridRetriever(vector_store=store, k=k)
            strategies = ("vector_only", "keyword_only", "hybrid")
            per_strategy: dict[str, list[dict[str, Any]]] = {
                name: [] for name in strategies
            }
            for row in rows:
                relevant = {
                    str(item)
                    for item in (row.get("relevant_record_ids") or [])
                    if item
                }
                query = build_technique_question(
                    str(row.get("targetType") or ""),
                    row.get("details"),
                )
                for strategy in strategies:
                    documents = _search_ranked(store, retriever, query, strategy, k)
                    ranked = _ranked_record_ids(documents)
                    per_strategy[strategy].append(
                        {
                            "id": row.get("id"),
                            "ranked_record_ids": ranked,
                            "recall_at_1": _recall_at_k(ranked, relevant, 1),
                            "recall_at_3": _recall_at_k(ranked, relevant, 3),
                            "recall_at_5": _recall_at_k(ranked, relevant, 5),
                            "hit_rate_at_5": _hit_at_k(ranked, relevant, 5),
                            "mrr_at_10": _mrr_at_k(ranked, relevant, 10),
                        }
                    )
            metrics = {
                name: _strategy_metrics(items) for name, items in per_strategy.items()
            }
            chunk_count = store.count()
        finally:
            store.close()
        return {
            "work_root": str(work_root),
            "k": k,
            "question_count": len(rows),
            "chunk_count": chunk_count,
            "metrics": metrics,
            "per_question": per_strategy,
            "network_attempts": guard.attempts,
        }


def mode_quote_limits(payload: dict[str, Any]) -> dict[str, Any]:
    """Force over-limit technique quotes and expect trim or refusal."""
    with NetworkGuard() as guard:
        _prepare(payload)
        _seed()
        from langchain_core.messages import AIMessage

        from app.src.rag.graph import run_technique_suggest
        from app.src.rag.grounding import MAX_QUOTE_CHARS
        from app.src.rag.providers import build_chat
        from app.src.rag.retriever import TenantHybridRetriever
        from app.src.rag.service import build_store
        from app.src.rag.techniques import build_technique_question

        store = build_store("istqb-reference")
        try:
            retriever = TenantHybridRetriever(vector_store=store, k=5)
            query = build_technique_question(
                payload.get(
                    "targetType",
                    "booking form with price bands and date limits",
                ),
                None,
            )
            documents = retriever.hybrid_search(query, k=5)
            long_doc = max(documents, key=lambda document: len(document.page_content))
            long_id = str(long_doc.metadata.get("id") or long_doc.id or "")
            over_limit = long_doc.page_content[: MAX_QUOTE_CHARS + 80]
            if len(over_limit) <= MAX_QUOTE_CHARS:
                over_limit = (long_doc.page_content + " " + long_doc.page_content)[
                    : MAX_QUOTE_CHARS + 80
                ]

            class OverLimitChat:
                def invoke(self, messages, **kwargs):  # noqa: ANN001
                    return AIMessage(
                        content=json.dumps(
                            {
                                "answerable": True,
                                "suggestions": [
                                    {
                                        "technique": "Boundary probes",
                                        "whyRelevant": "Forced over-limit quote for eval.",
                                        "claims": [
                                            {
                                                "chunk_id": long_id,
                                                "quote": over_limit,
                                            }
                                        ],
                                    }
                                ],
                            }
                        )
                    )

            stub = OverLimitChat()
            chat = build_chat(
                "licensed_reference",
                gemini_factory=lambda _m: stub,
                ollama_factory=lambda _m: stub,
            )
            result = run_technique_suggest(
                payload.get(
                    "targetType",
                    "booking form with price bands and date limits",
                ),
                details=None,
                tenant_id="istqb-reference",
                max_suggestions=3,
                store_factory=lambda _tid, _store=store: _store,
                chat_override=chat,
                embedder_id=store.embedder_id,
            ).to_dict()
        finally:
            store.close()

        quote_lengths: list[int] = []
        for suggestion in result.get("suggestions") or []:
            for citation in suggestion.get("citations") or []:
                quote_lengths.append(len(str(citation.get("quote") or "")))
        return {
            "result": result,
            "forced_quote_length": len(over_limit),
            "max_quote_chars": MAX_QUOTE_CHARS,
            "result_quote_lengths": quote_lengths,
            "network_attempts": guard.attempts,
        }


def mode_prompt_instructions(payload: dict[str, Any]) -> dict[str, Any]:
    """Return technique prompt text for offline assertion (no network)."""
    with NetworkGuard() as guard:
        from app.src.rag.techniques import technique_prompt_instructions

        max_suggestions = int(payload.get("maxSuggestions", 3))
        prompt = technique_prompt_instructions(max_suggestions=max_suggestions)
        return {
            "prompt": prompt,
            "maxSuggestions": max_suggestions,
            "network_attempts": guard.attempts,
        }


def main() -> None:
    payload = json.load(sys.stdin)
    mode = payload.get("mode")
    handlers = {
        "covered_target": mode_covered_target,
        "uncovered_target": mode_uncovered_target,
        "forged_citations": mode_forged_citations,
        "non_reference_tenant": mode_non_reference_tenant,
        "reference_lookup": mode_reference_lookup,
        "labelled_eval": mode_labelled_eval,
        "retrieval_metrics": mode_retrieval_metrics,
        "quote_limits": mode_quote_limits,
        "prompt_instructions": mode_prompt_instructions,
    }
    if mode not in handlers:
        raise SystemExit(f"Unknown mode: {mode}")
    json.dump(handlers[mode](payload), sys.stdout)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
