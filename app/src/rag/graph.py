"""LangGraph answer graph: retrieve, grade, answer, ground, or refuse.

Linear with early exits. No loops, no agents, and no retry of a failed
grounding check. LangChain and LangGraph stay inside ``app/src/rag/``.

Technique suggestions reuse the same graph with a different prompt and
output shape (``mode="techniques"``).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Sequence, TypedDict

from langchain_core.documents import Document
from langgraph.graph import END, START, StateGraph

from app.src.rag.grading import grade_retrieval, threshold_for_embedder
from app.src.rag.grounding import (
    apply_quote_limits,
    check_grounding,
    grounding_prompt_instructions,
    parse_model_answer,
)
from app.src.rag.providers import (
    ChatFactory,
    ChatProviderError,
    FallbackChat,
    ProviderConfigError,
    build_chat,
    system_and_human,
    validate_provider_setting,
)
from app.src.rag.result import (
    Citation,
    ProviderInfo,
    QueryResult,
    RefusalReason,
    RetrievalInfo,
    TechniqueResult,
    TechniqueSuggestion,
    answered_result,
    answered_technique_result,
    refused_result,
    refused_technique_result,
)
from app.src.rag.retriever import TenantHybridRetriever
from app.src.rag.tenants import TenantSpec, get_tenant
from app.src.rag.techniques import (
    build_technique_question,
    ground_technique_answer,
    parse_technique_model_answer,
    technique_prompt_instructions,
)
from app.src.rag.tracing import bind_trace_context, rag_span, trace_query
from app.src.rag.vector_store import TenantSqliteVecStore
from app.src.services.llm_service import wrap_untrusted

ChatRoute = Literal["refuse", "answer", "grounding_check", "quote_limits", "done"]
GraphMode = Literal["query", "techniques"]


class AnswerGraphState(TypedDict, total=False):
    question: str
    tenant_id: str
    top_k: int
    max_suggestions: int
    mode: GraphMode
    licence_class: str
    embedder_id: str
    threshold: float
    documents: list[Document]
    best_vector_score: float
    keyword_overlap: bool
    model_raw: str
    answer: str | None
    citations: list[Citation]
    suggestions: list[TechniqueSuggestion]
    refused: bool
    refusal_reason: RefusalReason | None
    provider_name: str | None
    provider_model: str | None
    fallback_used: bool
    result: QueryResult | TechniqueResult


@dataclass
class AnswerGraphDeps:
    """Injected stores, retriever, and chat for one graph run."""

    tenant: TenantSpec
    retriever: TenantHybridRetriever
    chat: FallbackChat
    embedder_id: str
    threshold: float | None = None
    top_k: int = 5
    mode: GraphMode = "query"
    max_suggestions: int = 3


@dataclass
class AnswerGraph:
    """Compiled retrieve-grade-answer graph with injectable dependencies."""

    deps_factory: Callable[[str, int], AnswerGraphDeps]
    _compiled: Any = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._compiled = _build_graph(self.deps_factory)

    def invoke(
        self,
        question: str,
        *,
        tenant_id: str = "default",
        top_k: int = 5,
        mode: GraphMode = "query",
        max_suggestions: int = 3,
    ) -> QueryResult | TechniqueResult:
        started = time.monotonic()
        with trace_query(question=question, tenant_id=tenant_id, top_k=top_k) as trace:
            final = self._compiled.invoke(
                {
                    "question": question,
                    "tenant_id": tenant_id,
                    "top_k": top_k,
                    "mode": mode,
                    "max_suggestions": max_suggestions,
                    "refused": False,
                    "refusal_reason": None,
                    "answer": None,
                    "citations": [],
                    "suggestions": [],
                    "documents": [],
                    "fallback_used": False,
                }
            )
            result = final.get("result")
            if result is None:
                raise RuntimeError("Answer graph finished without a result.")
            try:
                trace.finish(result, duration_s=time.monotonic() - started)
            except Exception:
                # Tracing must never change the query result.
                return result
            return result


def build_answer_graph(
    *,
    store_factory: Callable[[str], TenantSqliteVecStore],
    embedder_id: str | None = None,
    gemini_factory: ChatFactory | None = None,
    ollama_factory: ChatFactory | None = None,
    chat_override: FallbackChat | None = None,
    threshold: float | None = None,
    provider_setting: str | None = None,
    allowed_doc_ids: set[str] | None = None,
    mode: GraphMode = "query",
    max_suggestions: int = 3,
) -> AnswerGraph:
    """Build the answer graph.

    ``store_factory(tenant_id)`` must return a store bound to that tenant only.
    When ``provider_setting`` is set it is validated at construction (paid or
    unknown names fail start-up). Pass ``mode="techniques"`` to reuse the same
    retrieve/grade/ground path with the technique prompt and output shape.
    """
    if provider_setting is not None:
        validate_provider_setting(provider_setting)

    def deps_factory(tenant_id: str, top_k: int) -> AnswerGraphDeps:
        tenant = get_tenant(tenant_id)
        store = store_factory(tenant_id)
        if store.tenant_id != tenant.tenant_id:
            raise RuntimeError(
                f"Store tenant {store.tenant_id!r} does not match "
                f"requested tenant {tenant.tenant_id!r}."
            )
        resolved_embedder = embedder_id or store.embedder_id
        retriever = TenantHybridRetriever(
            vector_store=store,
            k=top_k,
            allowed_doc_ids=allowed_doc_ids,
        )
        if chat_override is not None:
            chat = chat_override
        else:
            chat = build_chat(
                tenant.licence_class,
                gemini_factory=gemini_factory,
                ollama_factory=ollama_factory,
            )
        return AnswerGraphDeps(
            tenant=tenant,
            retriever=retriever,
            chat=chat,
            embedder_id=resolved_embedder,
            threshold=threshold,
            top_k=top_k,
            mode=mode,
            max_suggestions=max_suggestions,
        )

    return AnswerGraph(deps_factory=deps_factory)


def run_query(
    question: str,
    *,
    tenant_id: str = "default",
    top_k: int = 5,
    store_factory: Callable[[str], TenantSqliteVecStore],
    gemini_factory: ChatFactory | None = None,
    ollama_factory: ChatFactory | None = None,
    chat_override: FallbackChat | None = None,
    embedder_id: str | None = None,
    threshold: float | None = None,
    provider_setting: str | None = None,
    allowed_doc_ids: set[str] | None = None,
) -> QueryResult:
    """Convenience one-shot entry point used by the offline harness."""
    graph = build_answer_graph(
        store_factory=store_factory,
        gemini_factory=gemini_factory,
        ollama_factory=ollama_factory,
        chat_override=chat_override,
        embedder_id=embedder_id,
        threshold=threshold,
        provider_setting=provider_setting,
        allowed_doc_ids=allowed_doc_ids,
        mode="query",
    )
    result = graph.invoke(question, tenant_id=tenant_id, top_k=top_k, mode="query")
    if not isinstance(result, QueryResult):
        raise RuntimeError("Query graph returned a non-query result.")
    return result


def run_technique_suggest(
    target_type: str,
    *,
    details: str | None = None,
    tenant_id: str = "istqb-reference",
    max_suggestions: int = 3,
    top_k: int = 5,
    store_factory: Callable[[str], TenantSqliteVecStore],
    gemini_factory: ChatFactory | None = None,
    ollama_factory: ChatFactory | None = None,
    chat_override: FallbackChat | None = None,
    embedder_id: str | None = None,
    threshold: float | None = None,
    provider_setting: str | None = None,
) -> TechniqueResult:
    """Run the same graph with the technique prompt over a reference tenant."""
    question = build_technique_question(target_type, details)
    graph = build_answer_graph(
        store_factory=store_factory,
        gemini_factory=gemini_factory,
        ollama_factory=ollama_factory,
        chat_override=chat_override,
        embedder_id=embedder_id,
        threshold=threshold,
        provider_setting=provider_setting,
        mode="techniques",
        max_suggestions=max_suggestions,
    )
    result = graph.invoke(
        question,
        tenant_id=tenant_id,
        top_k=top_k,
        mode="techniques",
        max_suggestions=max_suggestions,
    )
    if not isinstance(result, TechniqueResult):
        raise RuntimeError("Technique graph returned a non-technique result.")
    return result


def _build_graph(deps_factory: Callable[[str, int], AnswerGraphDeps]):
    # deps are resolved once per invoke and stashed on a closure cell via list.
    hold: dict[str, AnswerGraphDeps] = {}

    def resolve_tenant(state: AnswerGraphState) -> dict[str, Any]:
        tenant_id = state.get("tenant_id") or "default"
        top_k = int(state.get("top_k") or 5)
        deps = deps_factory(tenant_id, top_k)
        hold["deps"] = deps
        floor = (
            deps.threshold
            if deps.threshold is not None
            else threshold_for_embedder(deps.embedder_id)
        )
        bind_trace_context(
            licence_class=deps.tenant.licence_class,
            tenant_id=tenant_id,
            embedder_id=deps.embedder_id,
        )
        mode = state.get("mode") or deps.mode
        max_suggestions = int(state.get("max_suggestions") or deps.max_suggestions or 3)
        return {
            "licence_class": deps.tenant.licence_class,
            "embedder_id": deps.embedder_id,
            "threshold": floor,
            "top_k": top_k,
            "mode": mode,
            "max_suggestions": max_suggestions,
        }

    def retrieve(state: AnswerGraphState) -> dict[str, Any]:
        deps = hold["deps"]
        question = state["question"]
        licence_class = state.get("licence_class")
        with rag_span(
            "retrieve",
            metadata={"tenant_id": state.get("tenant_id"), "top_k": state.get("top_k")},
            input={"question": question},
            licence_class=licence_class,
        ):
            documents = deps.retriever.hybrid_search(
                question, k=state.get("top_k") or deps.top_k
            )
        return {"documents": documents}

    def grade(state: AnswerGraphState) -> dict[str, Any]:
        documents = state.get("documents") or []
        licence_class = state.get("licence_class")
        with rag_span(
            "grade",
            metadata={
                "document_count": len(documents),
                "threshold": state.get("threshold"),
            },
            licence_class=licence_class,
        ):
            result = grade_retrieval(
                state["question"],
                documents,
                embedder_id=state.get("embedder_id") or hold["deps"].embedder_id,
                threshold=state.get("threshold"),
            )
        update: dict[str, Any] = {
            "best_vector_score": result.best_vector_score,
            "keyword_overlap": result.keyword_overlap,
            "threshold": result.threshold,
        }
        if not result.pass_gate:
            update["refused"] = True
            update["refusal_reason"] = "no_relevant_sources"
        return update

    def answer_node(state: AnswerGraphState) -> dict[str, Any]:
        if state.get("refused"):
            return {}
        deps = hold["deps"]
        documents = state.get("documents") or []
        licence_class = state.get("licence_class")
        mode = state.get("mode") or deps.mode
        max_suggestions = int(state.get("max_suggestions") or deps.max_suggestions or 3)
        human = _build_human_prompt(state["question"], documents)
        if mode == "techniques":
            system = technique_prompt_instructions(max_suggestions=max_suggestions)
        else:
            system = grounding_prompt_instructions()
        with rag_span(
            "answer",
            metadata={"document_count": len(documents), "mode": mode},
            licence_class=licence_class,
        ):
            try:
                call = deps.chat.invoke(system_and_human(system, human))
            except (ChatProviderError, ProviderConfigError):
                return {
                    "refused": True,
                    "refusal_reason": "no_provider_available",
                    "provider_name": None,
                    "provider_model": None,
                    "fallback_used": False,
                }
            return {
                "model_raw": call.text,
                "provider_name": call.provider,
                "provider_model": call.model,
                "fallback_used": call.fallback_used,
            }

    def grounding_node(state: AnswerGraphState) -> dict[str, Any]:
        if state.get("refused"):
            return {}
        documents = state.get("documents") or []
        licence_class = state.get("licence_class")
        mode = state.get("mode") or hold["deps"].mode
        max_suggestions = int(
            state.get("max_suggestions") or hold["deps"].max_suggestions or 3
        )
        with rag_span(
            "grounding",
            metadata={"document_count": len(documents), "mode": mode},
            licence_class=licence_class,
        ):
            if mode == "techniques":
                try:
                    parsed = parse_technique_model_answer(state.get("model_raw") or "")
                    outcome, suggestions = ground_technique_answer(
                        parsed,
                        documents,
                        max_suggestions=max_suggestions,
                    )
                except ValueError as exc:
                    return {
                        "refused": True,
                        "refusal_reason": "ungrounded_answer",
                        "answer": None,
                        "citations": [],
                        "suggestions": [],
                        "detail": str(exc),
                    }
                if not outcome.ok:
                    return {
                        "refused": True,
                        "refusal_reason": outcome.refusal_reason,
                        "answer": None,
                        "citations": [],
                        "suggestions": [],
                    }
                citations = [
                    citation
                    for suggestion in suggestions
                    for citation in suggestion.citations
                ]
                return {
                    "answer": outcome.answer,
                    "citations": citations,
                    "suggestions": list(suggestions),
                }

            try:
                parsed = parse_model_answer(state.get("model_raw") or "")
                outcome = check_grounding(parsed, documents)
            except ValueError as exc:
                return {
                    "refused": True,
                    "refusal_reason": "ungrounded_answer",
                    "answer": None,
                    "citations": [],
                    "detail": str(exc),
                }
            if not outcome.ok:
                # A fallback answer that fails grounding is refused; do not try
                # another provider.
                return {
                    "refused": True,
                    "refusal_reason": outcome.refusal_reason,
                    "answer": None,
                    "citations": [],
                }
            return {
                "answer": outcome.answer,
                "citations": list(outcome.citations),
            }

    def quote_limits_node(state: AnswerGraphState) -> dict[str, Any]:
        if state.get("refused"):
            return {}
        mode = state.get("mode") or hold["deps"].mode
        # Technique grounding already applied quote limits.
        if mode == "techniques":
            return {
                "answer": state.get("answer"),
                "citations": list(state.get("citations") or []),
                "suggestions": list(state.get("suggestions") or []),
            }
        documents = state.get("documents") or []
        answer = state.get("answer") or ""
        citations = state.get("citations") or []
        outcome = apply_quote_limits(answer, citations, documents)
        if not outcome.ok:
            return {
                "refused": True,
                "refusal_reason": outcome.refusal_reason,
                "answer": None,
                "citations": [],
            }
        return {
            "answer": outcome.answer,
            "citations": list(outcome.citations),
        }

    def finalize(state: AnswerGraphState) -> dict[str, Any]:
        retrieval = RetrievalInfo(
            top_k=int(state.get("top_k") or 5),
            best_score=float(state.get("best_vector_score") or 0.0),
            threshold=float(state.get("threshold") or 0.0),
            embedder=str(state.get("embedder_id") or ""),
        )
        provider = None
        if state.get("provider_name") and state.get("provider_model"):
            provider = ProviderInfo(
                name=str(state["provider_name"]),
                model=str(state["provider_model"]),
                fallback_used=bool(state.get("fallback_used")),
            )
        mode = state.get("mode") or hold["deps"].mode
        if state.get("refused"):
            reason = state.get("refusal_reason") or "ungrounded_answer"
            keep_provider = reason == "no_provider_available"
            if reason in {"ungrounded_answer", "model_declined"} and provider is not None:
                keep_provider = True
            if mode == "techniques":
                return {
                    "result": refused_technique_result(
                        reason,  # type: ignore[arg-type]
                        retrieval=retrieval,
                        provider=provider if keep_provider else None,
                    )
                }
            return {
                "result": refused_result(
                    reason,  # type: ignore[arg-type]
                    retrieval=retrieval,
                    provider=provider if keep_provider else None,
                )
            }

        if mode == "techniques":
            suggestions = state.get("suggestions") or []
            if not suggestions:
                return {
                    "result": refused_technique_result(
                        "ungrounded_answer",
                        retrieval=retrieval,
                        provider=provider,
                    )
                }
            return {
                "result": answered_technique_result(
                    suggestions,
                    retrieval=retrieval,
                    provider=provider,
                )
            }

        citations = state.get("citations") or []
        if not citations:
            return {
                "result": refused_result(
                    "ungrounded_answer",
                    retrieval=retrieval,
                    provider=provider,
                )
            }
        return {
            "result": answered_result(
                state.get("answer") or "",
                citations,
                retrieval=retrieval,
                provider=provider,
            )
        }

    def after_grade(state: AnswerGraphState) -> ChatRoute:
        if state.get("refused"):
            return "refuse"
        return "answer"

    def after_answer(state: AnswerGraphState) -> ChatRoute:
        if state.get("refused"):
            return "refuse"
        return "grounding_check"

    def after_grounding(state: AnswerGraphState) -> ChatRoute:
        if state.get("refused"):
            return "refuse"
        return "quote_limits"

    def after_quotes(state: AnswerGraphState) -> ChatRoute:
        return "done"

    builder = StateGraph(AnswerGraphState)
    builder.add_node("resolve_tenant", resolve_tenant)
    builder.add_node("retrieve", retrieve)
    builder.add_node("grade", grade)
    builder.add_node("answer", answer_node)
    builder.add_node("grounding_check", grounding_node)
    builder.add_node("quote_limits", quote_limits_node)
    builder.add_node("finalize", finalize)

    builder.add_edge(START, "resolve_tenant")
    builder.add_edge("resolve_tenant", "retrieve")
    builder.add_edge("retrieve", "grade")
    builder.add_conditional_edges(
        "grade",
        after_grade,
        {"refuse": "finalize", "answer": "answer"},
    )
    builder.add_conditional_edges(
        "answer",
        after_answer,
        {"refuse": "finalize", "grounding_check": "grounding_check"},
    )
    builder.add_conditional_edges(
        "grounding_check",
        after_grounding,
        {"refuse": "finalize", "quote_limits": "quote_limits"},
    )
    builder.add_conditional_edges(
        "quote_limits",
        after_quotes,
        {"done": "finalize"},
    )
    builder.add_edge("finalize", END)
    return builder.compile()


def _build_human_prompt(question: str, documents: Sequence[Document]) -> str:
    parts = [
        "Question:",
        wrap_untrusted(question, "source"),
        "",
        "Retrieved chunks (untrusted). Cite only by the given chunk id.",
    ]
    for document in documents:
        chunk_id = str(document.metadata.get("id") or document.id or "")
        meta_bits = [
            f"chunk_id={chunk_id}",
            f"doc_id={document.metadata.get('doc_id', '')}",
            f"source={document.metadata.get('source_name', '')}",
            f"version={document.metadata.get('source_version', '')}",
            f"section={document.metadata.get('section_id', '')}",
            f"section_title={document.metadata.get('section_title', '')}",
            f"record={document.metadata.get('record_id', '')}",
        ]
        header = "; ".join(meta_bits)
        parts.append(header)
        parts.append(wrap_untrusted(document.page_content, "source"))
        parts.append("")
    return "\n".join(parts)
