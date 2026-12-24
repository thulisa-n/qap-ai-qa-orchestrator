"""JSON stdin harness for offline answer-graph pytest checks.

``app/tests`` must not import ``app.src.rag``. Tests drive this module with
``python -m app.src.rag.offline_graph_harness``. Stub/fake models only; the
harness fails if a real network connection is attempted.
"""

from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.messages import AIMessage, BaseMessage

from app.src.rag.graph import run_query
from app.src.rag.grounding import (
    MAX_ANSWER_QUOTE_CHARS,
    MAX_QUOTE_CHARS,
    Claim,
    ModelAnswer,
    _answer_depends_on_full_quote,
    _is_whole_section,
    _quote_in_chunk,
    apply_quote_limits,
    check_grounding,
)
from app.src.rag.offline_harness import CountingEmbeddings, _metadata
from app.src.rag.provider_policy import (
    GEMINI_CHAT_MODEL,
    LICENSED_REFERENCE,
    OLLAMA_CHAT_MODEL,
    OWNER_PRIVATE,
    PRIVATE_LICENCE_CLASSES,
    SYNTHETIC,
    ModelRef,
    ProviderPolicyError,
    allowed_chat_models,
    assert_provider_allowed,
    gemini_allowed,
    ollama_chat_model,
)
from app.src.rag.providers import (
    FallbackChat,
    ProviderConfigError,
    build_chat,
    is_fallback_error,
    validate_provider_setting,
)
from app.src.rag.result import Citation
from app.src.rag.tenants import TENANTS
from app.src.rag.vector_store import TenantSqliteVecStore


class NetworkGuard:
    """Fail the test process if any real TCP connection is attempted."""

    def __init__(self) -> None:
        self.attempts: list[str] = []
        self._original = socket.create_connection

    def __enter__(self) -> NetworkGuard:
        guard = self

        def blocked(address, *args, **kwargs):  # noqa: ANN001
            guard.attempts.append(repr(address))
            raise RuntimeError(
                f"Offline RAG graph test attempted a real network connection to {address!r}"
            )

        socket.create_connection = blocked  # type: ignore[assignment]
        return self

    def __exit__(self, *exc: object) -> None:
        socket.create_connection = self._original  # type: ignore[assignment]


class StubChat:
    """Deterministic chat stand-in with an ``invoke`` matching LangChain chats."""

    def __init__(
        self,
        script: str | Callable[[Sequence[BaseMessage]], str] | BaseException,
        *,
        name: str = "stub",
    ):
        self._script = script
        self.name = name
        self.calls = 0
        self.messages_seen: list[list[BaseMessage]] = []

    def invoke(self, messages: Sequence[BaseMessage] | str, **kwargs: Any) -> AIMessage:
        self.calls += 1
        if isinstance(messages, str):
            recorded: list[BaseMessage] = []
        else:
            recorded = list(messages)
        self.messages_seen.append(recorded)
        if isinstance(self._script, BaseException):
            raise self._script
        if callable(self._script) and not isinstance(self._script, (str, bytes)):
            text = self._script(recorded)
        else:
            text = self._script
        return AIMessage(content=str(text))


class HttpStatusError(RuntimeError):
    """Stand-in transport error with an HTTP status code."""

    def __init__(self, status_code: int, message: str = ""):
        super().__init__(message or f"HTTP {status_code}")
        self.status_code = status_code


class RecordingGeminiChat:
    """Records construction and calls; used to prove private tenants skip Gemini."""

    constructed = 0
    called = 0

    def __init__(self, model: str):
        type(self).constructed += 1
        self.model = model

    def invoke(self, messages: Sequence[BaseMessage] | str, **kwargs: Any) -> AIMessage:
        type(self).called += 1
        raise RuntimeError("Gemini must not be called for private tenants.")


def _petpal_documents() -> list[Document]:
    rows = [
        (
            "REQ-BOOK-03",
            "The grooming cancellation window is 24 hours before the appointment start.",
            "Booking > Cancellation",
        ),
        (
            "REQ-BOOK-04",
            "A grooming booking holds a deposit of 15 studio credits.",
            "Booking > Deposit",
        ),
        (
            "TC-014",
            "Grooming cancellation window covers REQ-BOOK-03 for Clover at Maple Whisker Studio.",
            "Test plan",
        ),
    ]
    docs: list[Document] = []
    for index, (record_id, text, heading) in enumerate(rows):
        meta = _metadata(
            tenant_id="default",
            doc_id="petpal-fixture",
            source_name="PetPal Appointments fixture",
            text=text,
            record_id=record_id,
            section_id=record_id,
            section_title=heading,
            heading_path=heading,
            char_start=index * 100,
            char_end=index * 100 + len(text),
            licence_class=SYNTHETIC,
        )
        meta["id"] = meta["content_hash"]
        docs.append(Document(page_content=text, metadata=meta, id=meta["id"]))
    return docs


def _reference_standin_documents() -> list[Document]:
    """Synthetic stand-in reference text only — no ISTQB content."""
    long_body = (
        "Section Alpha of the PetPal Technique Stand-in Guide describes range checks "
        "for studio credit bands. " * 20
    )
    short_body = (
        "Section Beta notes that boundary checks apply at the lowest and highest "
        "credit band edges for Maple Whisker Studio bookings."
    )
    rows = [
        ("ST-4.2", long_body, "4.2", "Range checks"),
        ("ST-4.3", short_body, "4.3", "Boundary checks"),
    ]
    docs: list[Document] = []
    for index, (record_id, text, section_id, title) in enumerate(rows):
        meta = _metadata(
            tenant_id="istqb-reference",
            doc_id="technique-standin-v1",
            source_name="PetPal Technique Stand-in Guide",
            text=text,
            record_id=record_id,
            section_id=section_id,
            section_title=title,
            heading_path=f"{section_id} {title}",
            char_start=index * 1000,
            char_end=index * 1000 + len(text),
            licence_class=LICENSED_REFERENCE,
            copyright_holder="Synthetic Stand-in Authors",
        )
        meta["id"] = meta["content_hash"]
        docs.append(Document(page_content=text, metadata=meta, id=meta["id"]))
    return docs


def _open_store(
    db_path: Path,
    documents: Sequence[Document],
    *,
    tenant_id: str,
    licence_class: str,
    embedder: Embeddings | None = None,
) -> TenantSqliteVecStore:
    embedder = embedder or CountingEmbeddings()
    store = TenantSqliteVecStore(
        db_path,
        embedder,
        tenant_id=tenant_id,
        licence_class=licence_class,
        force_python_fallback=True,
        embedder_id="fixture:counting",
    )
    store.add_documents(list(documents))
    return store


def _grounded_script(documents: Sequence[Document], *, answerable: bool = True) -> str:
    if not answerable:
        return json.dumps({"answerable": False, "answer": "", "claims": []})
    first = documents[0]
    chunk_id = str(first.metadata.get("id") or first.id)
    quote = first.page_content[:80]
    answer = f"The sources say: {quote[:40]} [C1]."
    return json.dumps(
        {
            "answerable": True,
            "answer": answer,
            "claims": [{"chunk_id": chunk_id, "quote": quote}],
        }
    )


def mode_refuse_out_of_scope(payload: dict[str, Any]) -> dict[str, Any]:
    with NetworkGuard() as guard:
        root = Path(payload["work_root"])
        docs = _petpal_documents()
        store = _open_store(
            root / "default.sqlite",
            docs,
            tenant_id="default",
            licence_class=SYNTHETIC,
        )
        # Stub would invent an answer if called; gate 1 must refuse first.
        called = {"n": 0}

        def script(_messages: Sequence[BaseMessage]) -> str:
            called["n"] += 1
            return _grounded_script(docs)

        chat = build_chat(
            SYNTHETIC,
            gemini_factory=lambda model: StubChat(script, name="gemini"),
            ollama_factory=lambda model: StubChat(script, name="ollama"),
        )
        # Questions chosen so no meaningful keyword overlaps PetPal chunks.
        questions = payload.get("questions") or [
            "Who won the 1998 world cup final?",
            "What is the atomic mass of cobalt?",
            "How many moons does Neptune have?",
        ]
        results = []
        for question in questions:
            outcome = run_query(
                question,
                tenant_id="default",
                top_k=3,
                store_factory=lambda _tid, _store=store: _store,
                chat_override=chat,
                embedder_id="fixture:counting",
            )
            results.append(outcome.to_dict())
        store.close()
        return {
            "results": results,
            "model_calls": called["n"],
            "network_attempts": list(guard.attempts),
        }


def mode_refuse_near_miss(payload: dict[str, Any]) -> dict[str, Any]:
    """Near-miss: similar words, but stub declines; still a refusal with no citations."""
    with NetworkGuard() as guard:
        root = Path(payload["work_root"])
        docs = _petpal_documents()
        store = _open_store(
            root / "default.sqlite",
            docs,
            tenant_id="default",
            licence_class=SYNTHETIC,
        )

        def script(_messages: Sequence[BaseMessage]) -> str:
            return json.dumps({"answerable": False, "answer": "", "claims": []})

        chat = build_chat(
            SYNTHETIC,
            gemini_factory=lambda model: StubChat(script, name="gemini"),
            ollama_factory=lambda model: StubChat(script, name="ollama"),
        )
        questions = payload.get("questions") or [
            "What is the cancellation window for a rival grooming app called PetCare?",
            "Does Maple Whisker Studio refund airline tickets after grooming?",
        ]
        results = []
        for question in questions:
            outcome = run_query(
                question,
                tenant_id="default",
                top_k=3,
                store_factory=lambda _tid, _store=store: _store,
                chat_override=chat,
                embedder_id="fixture:counting",
                # Allow retrieval so the stub's model_declined path is exercised
                # when gate 1 would otherwise pass on shared keywords.
                threshold=0.0,
            )
            results.append(outcome.to_dict())
        store.close()
        return {
            "results": results,
            "network_attempts": list(guard.attempts),
        }


def mode_grounding_failures(payload: dict[str, Any]) -> dict[str, Any]:
    with NetworkGuard() as guard:
        root = Path(payload["work_root"])
        docs = _petpal_documents()
        store = _open_store(
            root / "default.sqlite",
            docs,
            tenant_id="default",
            licence_class=SYNTHETIC,
        )
        first_id = str(docs[0].metadata["id"])
        cases = {
            "made_up_quote": json.dumps(
                {
                    "answerable": True,
                    "answer": "Invented [C1].",
                    "claims": [
                        {
                            "chunk_id": first_id,
                            "quote": "This quote does not appear in any chunk at all.",
                        }
                    ],
                }
            ),
            "unknown_id": json.dumps(
                {
                    "answerable": True,
                    "answer": "Unknown id [C1].",
                    "claims": [
                        {"chunk_id": "chunk-does-not-exist", "quote": docs[0].page_content[:40]}
                    ],
                }
            ),
            "missing_citations": json.dumps(
                {
                    "answerable": True,
                    "answer": "No claims at all.",
                    "claims": [],
                }
            ),
            "answerable_false": json.dumps(
                {"answerable": False, "answer": "", "claims": []}
            ),
        }
        results: dict[str, Any] = {}
        for name, raw in cases.items():
            chat = build_chat(
                SYNTHETIC,
                gemini_factory=lambda model, raw=raw: StubChat(raw, name="gemini"),
                ollama_factory=lambda model, raw=raw: StubChat(raw, name="ollama"),
            )
            outcome = run_query(
                "What is the grooming cancellation window?",
                tenant_id="default",
                top_k=3,
                store_factory=lambda _tid, _store=store: _store,
                chat_override=chat,
                embedder_id="fixture:counting",
                threshold=0.0,
            )
            results[name] = outcome.to_dict()
        store.close()
        return {"results": results, "network_attempts": list(guard.attempts)}


def mode_quote_limits(payload: dict[str, Any]) -> dict[str, Any]:
    with NetworkGuard() as guard:
        root = Path(payload["work_root"])
        docs = _reference_standin_documents()
        store = _open_store(
            root / "ref.sqlite",
            docs,
            tenant_id="istqb-reference",
            licence_class=LICENSED_REFERENCE,
        )
        long_doc = docs[0]
        short_doc = docs[1]
        long_id = str(long_doc.metadata["id"])
        short_id = str(short_doc.metadata["id"])

        # Trim path: long quote shortened, answer does not embed the full quote.
        trim_quote = long_doc.page_content[:450]
        if len(trim_quote) <= MAX_QUOTE_CHARS:
            trim_quote = long_doc.page_content[: MAX_QUOTE_CHARS + 80]
        trim_payload = json.dumps(
            {
                "answerable": True,
                "answer": "Range checks cover studio credit bands [C1].",
                "claims": [{"chunk_id": long_id, "quote": trim_quote}],
            }
        )

        # Refuse path: answer embeds the full over-limit quote.
        refuse_quote = long_doc.page_content[:450]
        refuse_payload = json.dumps(
            {
                "answerable": True,
                "answer": f"Verbatim: {refuse_quote}",
                "claims": [{"chunk_id": long_id, "quote": refuse_quote}],
            }
        )

        # Whole-section refuse.
        whole_payload = json.dumps(
            {
                "answerable": True,
                "answer": "Copies the whole section [C1].",
                "claims": [
                    {"chunk_id": short_id, "quote": short_doc.page_content}
                ],
            }
        )

        # Budget path: two long quotes exceed 600 combined → trim or refuse.
        mid = long_doc.page_content[:280]
        other = long_doc.page_content[50:330]
        budget_payload = json.dumps(
            {
                "answerable": True,
                "answer": "Two extracts summarised without pasting them [C1][C2].",
                "claims": [
                    {"chunk_id": long_id, "quote": mid},
                    {"chunk_id": long_id, "quote": other},
                ],
            }
        )

        outcomes: dict[str, Any] = {}
        for name, raw in {
            "trim": trim_payload,
            "refuse_embedded": refuse_payload,
            "whole_section": whole_payload,
            "budget": budget_payload,
        }.items():
            ollama_only = FallbackChat(
                models=[(ModelRef("ollama", OLLAMA_CHAT_MODEL, "chat"), StubChat(raw))],
                licence_class=LICENSED_REFERENCE,
            )
            outcome = run_query(
                "What does section Alpha say about range checks?",
                tenant_id="istqb-reference",
                top_k=3,
                store_factory=lambda _tid, _store=store: _store,
                chat_override=ollama_only,
                embedder_id="fixture:counting",
                threshold=0.0,
            )
            outcomes[name] = outcome.to_dict()
        store.close()
        return {
            "results": outcomes,
            "max_quote_chars": MAX_QUOTE_CHARS,
            "max_answer_quote_chars": MAX_ANSWER_QUOTE_CHARS,
            "network_attempts": list(guard.attempts),
            "long_quote_len": len(trim_quote),
        }


def mode_provider_fallback(payload: dict[str, Any]) -> dict[str, Any]:
    with NetworkGuard() as guard:
        root = Path(payload["work_root"])
        docs = _petpal_documents()
        store = _open_store(
            root / "default.sqlite",
            docs,
            tenant_id="default",
            licence_class=SYNTHETIC,
        )
        good = _grounded_script(docs)
        cases: dict[str, Any] = {}

        def run_synthetic(gemini_script, ollama_script, case_name: str) -> dict[str, Any]:
            gemini_stub = StubChat(gemini_script, name="gemini")
            ollama_stub = StubChat(ollama_script, name="ollama")
            chat = build_chat(
                SYNTHETIC,
                gemini_factory=lambda model: gemini_stub,
                ollama_factory=lambda model: ollama_stub,
            )
            outcome = run_query(
                "What is the grooming cancellation window?",
                tenant_id="default",
                top_k=3,
                store_factory=lambda _tid, _store=store: _store,
                chat_override=chat,
                embedder_id="fixture:counting",
                threshold=0.0,
            )
            return {
                "result": outcome.to_dict(),
                "gemini_calls": gemini_stub.calls,
                "ollama_calls": ollama_stub.calls,
                "case": case_name,
            }

        cases["gemini_429"] = run_synthetic(
            HttpStatusError(429, "rate limited"),
            good,
            "gemini_429",
        )
        cases["gemini_5xx"] = run_synthetic(
            HttpStatusError(503, "unavailable"),
            good,
            "gemini_5xx",
        )
        cases["gemini_timeout"] = run_synthetic(
            TimeoutError("Gemini timed out"),
            good,
            "gemini_timeout",
        )
        cases["gemini_not_configured"] = run_synthetic(
            RuntimeError("GEMINI_API_KEY is not configured"),
            good,
            "gemini_not_configured",
        )
        cases["both_fail"] = run_synthetic(
            HttpStatusError(500, "boom"),
            ConnectionError("Ollama connection refused"),
            "both_fail",
        )

        # Fallback answer fails grounding → refuse; do not try another provider.
        bad_grounding = json.dumps(
            {
                "answerable": True,
                "answer": "Bad [C1].",
                "claims": [
                    {
                        "chunk_id": str(docs[0].metadata["id"]),
                        "quote": "not a real quote from the chunk",
                    }
                ],
            }
        )
        gemini_fail_then_bad = run_synthetic(
            HttpStatusError(429, "rate limited"),
            bad_grounding,
            "fallback_ungrounded",
        )
        cases["fallback_ungrounded"] = gemini_fail_then_bad

        # Private tenants: never call Gemini.
        RecordingGeminiChat.constructed = 0
        RecordingGeminiChat.called = 0
        private_results = {}
        for licence, tenant_id in (
            (LICENSED_REFERENCE, "istqb-reference"),
            (OWNER_PRIVATE, "owner-notes"),
        ):
            note_text = (
                "Local private note about studio lamp booking hours. "
                "The reading lamp bay opens at nine and closes at eight. "
                "Staff may extend a booking when the bay is free."
            )
            private_docs = [
                Document(
                    page_content=note_text,
                    metadata=_metadata(
                        tenant_id=tenant_id,
                        doc_id="private-note",
                        source_name="Private note",
                        text=note_text,
                        licence_class=licence,
                        record_id="NOTE-1",
                        section_id="1",
                        section_title="Lamp bay",
                    ),
                )
            ]
            private_docs[0].metadata["id"] = private_docs[0].metadata["content_hash"]
            private_docs[0].id = private_docs[0].metadata["id"]
            pdb = root / f"{tenant_id}.sqlite"
            pstore = _open_store(
                pdb,
                private_docs,
                tenant_id=tenant_id,
                licence_class=licence,
            )
            ollama_ok = _grounded_script(private_docs)
            chat = build_chat(
                licence,
                gemini_factory=lambda model: RecordingGeminiChat(model),
                ollama_factory=lambda model, raw=ollama_ok: StubChat(raw, name="ollama"),
            )
            if any(item.startswith("gemini:") for item in chat.provider_ids):
                raise RuntimeError("private chat chain must not list gemini")
            outcome = run_query(
                "What do the local notes say about lamp booking hours?",
                tenant_id=tenant_id,
                top_k=3,
                store_factory=lambda _tid, _store=pstore: _store,
                chat_override=chat,
                embedder_id="fixture:counting",
                threshold=0.0,
            )
            private_results[licence] = {
                "result": outcome.to_dict(),
                "provider_ids": list(chat.provider_ids),
            }
            # Ollama fails: still no Gemini.
            chat_fail = build_chat(
                licence,
                gemini_factory=lambda model: RecordingGeminiChat(model),
                ollama_factory=lambda model: StubChat(
                    ConnectionError("Ollama down"), name="ollama"
                ),
            )
            outcome_fail = run_query(
                "What do the local notes say about lamp booking hours?",
                tenant_id=tenant_id,
                top_k=3,
                store_factory=lambda _tid, _store=pstore: _store,
                chat_override=chat_fail,
                embedder_id="fixture:counting",
                threshold=0.0,
            )
            private_results[f"{licence}_ollama_down"] = {
                "result": outcome_fail.to_dict(),
                "provider_ids": list(chat_fail.provider_ids),
            }
            pstore.close()

        paid_error = None
        try:
            validate_provider_setting("anthropic")
        except ProviderConfigError as exc:
            paid_error = str(exc)
        unknown_error = None
        try:
            validate_provider_setting("paid-gemini-pro")
        except ProviderConfigError as exc:
            unknown_error = str(exc)

        store.close()
        return {
            "cases": cases,
            "private": private_results,
            "gemini_constructed_for_private": RecordingGeminiChat.constructed,
            "gemini_called_for_private": RecordingGeminiChat.called,
            "paid_error": paid_error,
            "unknown_error": unknown_error,
            "network_attempts": list(guard.attempts),
            "is_fallback_429": is_fallback_error(HttpStatusError(429)),
            "is_fallback_timeout": is_fallback_error(TimeoutError("t")),
            "tenants": {
                tenant_id: spec.licence_class for tenant_id, spec in TENANTS.items()
            },
            "gemini_chat_model": GEMINI_CHAT_MODEL,
            "ollama_chat_model": OLLAMA_CHAT_MODEL,
        }


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"{path} line {line_no} is not valid JSON: {exc}") from exc
        if not isinstance(row, dict):
            raise RuntimeError(f"{path} line {line_no} must be a JSON object")
        rows.append(row)
    return rows


def _documents_from_fixture(path: Path) -> list[Document]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    docs: list[Document] = []
    for item in payload["chunks"]:
        meta = dict(item["metadata"])
        chunk_id = str(item.get("id") or meta.get("content_hash") or "")
        meta["id"] = chunk_id
        docs.append(Document(page_content=item["page_content"], metadata=meta, id=chunk_id))
    return docs


def mode_labelled_refusals(payload: dict[str, Any]) -> dict[str, Any]:
    """Refuse labelled out-of-scope, near-miss, and cross-tenant questions."""
    with NetworkGuard() as guard:
        root = Path(payload["work_root"])
        repo = Path(__file__).resolve().parents[3]
        questions_path = Path(
            payload.get("questions_path") or (repo / "evals" / "rag" / "questions.jsonl")
        )
        fixture_path = Path(
            payload.get("fixture_path")
            or (repo / "app" / "tests" / "fixtures" / "rag" / "retrieval_eval_vectors.json")
        )
        refusal_types = set(
            payload.get("types") or ["out_of_scope", "near_miss", "cross_tenant"]
        )
        rows = [
            row
            for row in _load_jsonl(questions_path)
            if str(row.get("type") or "") in refusal_types
        ]
        refuse_questions = {
            str(row.get("question") or "")
            for row in rows
            if row.get("expect_refusal")
        }
        docs = _documents_from_fixture(fixture_path) if fixture_path.is_file() else _petpal_documents()
        store = _open_store(
            root / "labelled-refusals.sqlite",
            docs,
            tenant_id="default",
            licence_class=SYNTHETIC,
        )
        current = {"question": ""}
        declined = json.dumps({"answerable": False, "answer": "", "claims": []})

        def script(_messages: Sequence[BaseMessage]) -> str:
            question = current["question"]
            if question in refuse_questions or not question:
                return declined
            return declined

        chat = build_chat(
            SYNTHETIC,
            gemini_factory=lambda model: StubChat(script, name="gemini"),
            ollama_factory=lambda model: StubChat(script, name="ollama"),
        )
        results = []
        for row in rows:
            question = str(row.get("question") or "")
            current["question"] = question
            tenant_id = str(row.get("tenant") or "default")
            outcome = run_query(
                question,
                tenant_id=tenant_id,
                top_k=3,
                store_factory=lambda _tid, _store=store: _store,
                chat_override=chat,
                embedder_id="fixture:counting",
            )
            body = outcome.to_dict()
            results.append(
                {
                    "id": row.get("id"),
                    "type": row.get("type"),
                    "question": question,
                    "expect_refusal": bool(row.get("expect_refusal")),
                    "result": body,
                }
            )
        store.close()
        return {
            "results": results,
            "question_count": len(results),
            "network_attempts": list(guard.attempts),
        }


def mode_happy_path(payload: dict[str, Any]) -> dict[str, Any]:
    with NetworkGuard() as guard:
        root = Path(payload["work_root"])
        docs = _petpal_documents()
        store = _open_store(
            root / "default.sqlite",
            docs,
            tenant_id="default",
            licence_class=SYNTHETIC,
        )
        chat = build_chat(
            SYNTHETIC,
            gemini_factory=lambda model: StubChat(_grounded_script(docs), name="gemini"),
            ollama_factory=lambda model: StubChat("should not run", name="ollama"),
        )
        outcome = run_query(
            "What is the grooming cancellation window?",
            tenant_id="default",
            top_k=3,
            store_factory=lambda _tid, _store=store: _store,
            chat_override=chat,
            embedder_id="fixture:counting",
            threshold=0.0,
        )
        store.close()
        return {
            "result": outcome.to_dict(),
            "network_attempts": list(guard.attempts),
        }


def mode_ollama_json_format(payload: dict[str, Any]) -> dict[str, Any]:
    """Inspect default ChatOllama construction for native JSON mode (no network)."""
    with NetworkGuard() as guard:
        from app.src.rag.providers import _default_ollama_factory

        captured: dict[str, Any] = {}

        class RecordingChatOllama:
            def __init__(self, **kwargs: Any) -> None:
                captured.update(kwargs)
                self.format = kwargs.get("format")
                self.model = kwargs.get("model")

            def invoke(self, *args: Any, **kwargs: Any) -> Any:
                raise AssertionError("ChatOllama.invoke must not run in this harness mode")

        import langchain_ollama

        original = langchain_ollama.ChatOllama
        langchain_ollama.ChatOllama = RecordingChatOllama  # type: ignore[misc, assignment]
        try:
            chat = _default_ollama_factory(OLLAMA_CHAT_MODEL)
        finally:
            langchain_ollama.ChatOllama = original  # type: ignore[misc]

        live = _default_ollama_factory(OLLAMA_CHAT_MODEL)
        return {
            "captured_kwargs": captured,
            "captured_format": captured.get("format"),
            "recording_format": getattr(chat, "format", None),
            "live_format": getattr(live, "format", None),
            "live_class": type(live).__name__,
            "model": OLLAMA_CHAT_MODEL,
            "network_attempts": list(guard.attempts),
        }


def mode_quote_whitespace_matching(_payload: dict[str, Any]) -> dict[str, Any]:
    """Unit checks for whitespace-normalised verbatim quote matching.

    Synthetic studio-booking text only — no licensed syllabus content.
    """
    chunk = (
        "Studio lamp bookings open\n"
        "at 09:00 and close at\t18:00  on weekdays.\n"
        "Walk-ins need a 15-minute buffer."
    )
    verbatim_across_breaks = "Studio lamp bookings open at 09:00 and close at 18:00 on weekdays."
    paraphrased = "Studio lamp bookings start at nine and finish at six on weekdays."
    whitespace_only = "  \n\t  "
    whole_as_spaces = (
        "Studio lamp bookings open at 09:00 and close at 18:00 on weekdays. "
        "Walk-ins need a 15-minute buffer."
    )

    quote_match = _quote_in_chunk(verbatim_across_breaks, chunk)
    paraphrase_rejected = not _quote_in_chunk(paraphrased, chunk)
    empty_rejected = not _quote_in_chunk("", chunk)
    whitespace_rejected = not _quote_in_chunk(whitespace_only, chunk)
    whole_section = _is_whole_section(whole_as_spaces, chunk)

    document = Document(
        page_content=chunk,
        metadata={
            "id": "syn-chunk-1",
            "doc_id": "SYN-DOC-1",
            "source_name": "Synthetic Studio Guide",
            "source_version": "1.0",
            "section_id": "alpha",
            "section_title": "Lamp hours",
            "page": 1,
            "record_id": "SYN-REQ-01",
            "licence_class": LICENSED_REFERENCE,
            "copyright_holder": "Synthetic Corp",
            "vector_score": 0.9,
        },
    )
    grounded = check_grounding(
        ModelAnswer(
            answerable=True,
            answer="Lamp bookings open at 09:00 [C1].",
            claims=[Claim(chunk_id="syn-chunk-1", quote=verbatim_across_breaks)],
        ),
        [document],
    )
    ungrounded_paraphrase = check_grounding(
        ModelAnswer(
            answerable=True,
            answer="Paraphrase [C1].",
            claims=[Claim(chunk_id="syn-chunk-1", quote=paraphrased)],
        ),
        [document],
    )
    ungrounded_whitespace = check_grounding(
        ModelAnswer(
            answerable=True,
            answer="Blank quote [C1].",
            claims=[Claim(chunk_id="syn-chunk-1", quote=whitespace_only)],
        ),
        [document],
    )
    whole_limits = apply_quote_limits(
        "Copies the whole section [C1].",
        (
            Citation(
                id="C1",
                doc_id="SYN-DOC-1",
                source_name="Synthetic Studio Guide",
                source_version="1.0",
                section_id="alpha",
                section_title="Lamp hours",
                page=1,
                record_id="SYN-REQ-01",
                quote=whole_as_spaces,
                copyright="© Synthetic Corp",
                licence_class=LICENSED_REFERENCE,
                score=0.9,
                chunk_id="syn-chunk-1",
            ),
        ),
        [document],
    )

    # Over-limit quote whose answer embeds it with different internal newlines.
    long_body = ("Range checks cover studio credit bands. " * 20).strip()
    if len(long_body) <= MAX_QUOTE_CHARS:
        raise RuntimeError("Fixture quote must exceed MAX_QUOTE_CHARS")
    long_quote_newlines = long_body.replace(". ", ".\n", 2)
    answer_with_spaces = f"Verbatim: {long_body}"
    depends = _answer_depends_on_full_quote(answer_with_spaces, long_quote_newlines)
    depends_short = _answer_depends_on_full_quote(
        "short answer without the extract",
        long_quote_newlines,
    )

    return {
        "quote_match_across_breaks": quote_match,
        "paraphrase_rejected": paraphrase_rejected,
        "empty_rejected": empty_rejected,
        "whitespace_rejected": whitespace_rejected,
        "whole_section_after_ws_normalise": whole_section,
        "grounded_ok": grounded.ok,
        "paraphrase_refusal": ungrounded_paraphrase.refusal_reason,
        "whitespace_refusal": ungrounded_whitespace.refusal_reason,
        "whole_section_refused": (
            not whole_limits.ok and whole_limits.refusal_reason == "ungrounded_answer"
        ),
        "answer_depends_ws_normalised": depends,
        "answer_depends_absent": not depends_short,
        "max_quote_chars": MAX_QUOTE_CHARS,
    }


def mode_ollama_chat_model_env(payload: dict[str, Any]) -> dict[str, Any]:
    """Unit checks for ``QAP_OLLAMA_CHAT_MODEL`` default and override."""
    previous = os.environ.get("QAP_OLLAMA_CHAT_MODEL")
    results: dict[str, Any] = {
        "default_constant": OLLAMA_CHAT_MODEL,
    }

    def _snapshot(label: str, env_value: str | None) -> dict[str, Any]:
        if env_value is None:
            os.environ.pop("QAP_OLLAMA_CHAT_MODEL", None)
        else:
            os.environ["QAP_OLLAMA_CHAT_MODEL"] = env_value
        resolved = ollama_chat_model()
        synthetic = allowed_chat_models(SYNTHETIC)
        private: dict[str, Any] = {}
        for licence in sorted(PRIVATE_LICENCE_CLASSES):
            refs = allowed_chat_models(licence)
            gemini_blocked = False
            try:
                assert_provider_allowed(licence, "gemini")
            except ProviderPolicyError:
                gemini_blocked = True
            private[licence] = {
                "providers": [ref.provider for ref in refs],
                "models": [ref.model for ref in refs],
                "gemini_allowed": gemini_allowed(licence),
                "gemini_blocked": gemini_blocked,
            }
            chat = build_chat(
                licence,
                gemini_factory=lambda model: StubChat("{}", name="gemini"),
                ollama_factory=lambda model: StubChat("{}", name="ollama"),
            )
            private[licence]["build_providers"] = [
                ref.provider for ref, _ in chat.models
            ]
            private[licence]["build_models"] = [ref.model for ref, _ in chat.models]
        return {
            "label": label,
            "resolved": resolved,
            "synthetic_providers": [ref.provider for ref in synthetic],
            "synthetic_models": [ref.model for ref in synthetic],
            "private": private,
        }

    try:
        results["unset"] = _snapshot("unset", None)
        results["blank"] = _snapshot("blank", "   ")
        results["override"] = _snapshot("override", "qwen2.5:7b")
    finally:
        if previous is None:
            os.environ.pop("QAP_OLLAMA_CHAT_MODEL", None)
        else:
            os.environ["QAP_OLLAMA_CHAT_MODEL"] = previous

    return results


HANDLERS = {
    "refuse_out_of_scope": mode_refuse_out_of_scope,
    "refuse_near_miss": mode_refuse_near_miss,
    "grounding_failures": mode_grounding_failures,
    "quote_limits": mode_quote_limits,
    "provider_fallback": mode_provider_fallback,
    "happy_path": mode_happy_path,
    "labelled_refusals": mode_labelled_refusals,
    "ollama_json_format": mode_ollama_json_format,
    "quote_whitespace_matching": mode_quote_whitespace_matching,
    "ollama_chat_model_env": mode_ollama_chat_model_env,
}


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        print(f"offline_graph_harness expected JSON on stdin: {exc}", file=sys.stderr)
        return 1
    mode = payload.get("mode")
    handler = HANDLERS.get(mode)
    if handler is None:
        print(f"unknown mode {mode!r}", file=sys.stderr)
        return 1
    try:
        result = handler(payload)
    except Exception as exc:  # noqa: BLE001 - surface to pytest via stderr
        print(str(exc), file=sys.stderr)
        return 1
    json.dump(result, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
