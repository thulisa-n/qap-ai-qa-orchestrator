"""JSON stdin harness for optional Langfuse tracing checks.

``app/tests`` must not import ``app.src.rag``. Tests drive this module with
``python -m app.src.rag.offline_tracing_harness``. Stub models only. A
NetworkGuard blocks unexpected outbound connections; loopback to the
configured closed Langfuse port is allowed so the short host probe can run.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from langchain_core.messages import BaseMessage

from app.src.rag.graph import run_query
from app.src.rag.offline_graph_harness import (
    StubChat,
    _grounded_script,
    _open_store,
    _petpal_documents,
)
from app.src.rag.provider_policy import SYNTHETIC
from app.src.rag.providers import build_chat
from app.src.rag.tracing import (
    client_created,
    get_tracer,
    reset_tracing_state,
    tracing_enabled,
)


class NetworkGuard:
    """Record unexpected TCP attempts. Optionally allow one loopback port."""

    def __init__(self, *, allow_loopback_port: int | None = None) -> None:
        self.attempts: list[str] = []
        self.allow_loopback_port = allow_loopback_port
        self._original = socket.create_connection

    def __enter__(self) -> NetworkGuard:
        guard = self

        def guarded(address, *args, **kwargs):  # noqa: ANN001
            host = address[0] if isinstance(address, tuple) and address else address
            port = address[1] if isinstance(address, tuple) and len(address) > 1 else None
            loopback = host in {"127.0.0.1", "::1", "localhost"}
            if (
                loopback
                and guard.allow_loopback_port is not None
                and port == guard.allow_loopback_port
            ):
                return guard._original(address, *args, **kwargs)
            guard.attempts.append(repr(address))
            raise RuntimeError(
                f"Offline RAG tracing test attempted a real network connection to {address!r}"
            )

        socket.create_connection = guarded  # type: ignore[assignment]
        return self

    def __exit__(self, *exc: object) -> None:
        socket.create_connection = self._original  # type: ignore[assignment]


def _closed_loopback_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def _clear_langfuse_env() -> None:
    for key in (
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_" + "SECRET_KEY",
        "LANGFUSE_HOST",
        "LANGFUSE_BASE_URL",
        "RAG_TRACE_PRIVATE_CONTENT",
        "QAP_RAG_FORCE_NO_LANGFUSE",
    ):
        os.environ.pop(key, None)


def _run_happy_query(work_root: Path) -> dict[str, Any]:
    docs = _petpal_documents()
    store = _open_store(
        work_root / "default.sqlite",
        docs,
        tenant_id="default",
        licence_class=SYNTHETIC,
    )

    def script(_messages: Sequence[BaseMessage]) -> str:
        return _grounded_script(docs)

    chat = build_chat(
        SYNTHETIC,
        gemini_factory=lambda model: StubChat(script, name="gemini"),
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
    return outcome.to_dict()


def mode_env_unset(payload: dict[str, Any]) -> dict[str, Any]:
    _clear_langfuse_env()
    reset_tracing_state()
    with NetworkGuard() as guard:
        root = Path(payload["work_root"])
        enabled_before = tracing_enabled()
        tracer_before = get_tracer()
        result = _run_happy_query(root)
        return {
            "result": result,
            "tracing_enabled": tracing_enabled(),
            "tracing_enabled_before": enabled_before,
            "tracer_is_none": tracer_before is None and get_tracer() is None,
            "client_created": client_created(),
            "network_attempts": list(guard.attempts),
        }


def mode_unreachable_host(payload: dict[str, Any]) -> dict[str, Any]:
    _clear_langfuse_env()
    reset_tracing_state()
    port = int(payload.get("closed_port") or _closed_loopback_port())
    os.environ["LANGFUSE_PUBLIC_KEY"] = "harness-public"
    os.environ["LANGFUSE_" + "SECRET_KEY"] = "harness-token"
    os.environ["LANGFUSE_HOST"] = f"http://127.0.0.1:{port}"
    with NetworkGuard(allow_loopback_port=port) as guard:
        root = Path(payload["work_root"])
        started = time.monotonic()
        error = None
        result = None
        try:
            result = _run_happy_query(root)
        except Exception as exc:  # noqa: BLE001 - reported to pytest
            error = f"{type(exc).__name__}: {exc}"
        elapsed = time.monotonic() - started
        enabled_after_first = tracing_enabled()
        tracer_after_first = get_tracer()
        second_started = time.monotonic()
        second = _run_happy_query(root)
        second_elapsed = time.monotonic() - second_started
        return {
            "result": result,
            "second_result": second,
            "error": error,
            "elapsed_s": elapsed,
            "second_elapsed_s": second_elapsed,
            "tracing_enabled_after": enabled_after_first,
            "tracer_is_none": tracer_after_first is None,
            "client_created": client_created(),
            "closed_port": port,
            "network_attempts": list(guard.attempts),
        }


def mode_no_langfuse(payload: dict[str, Any]) -> dict[str, Any]:
    _clear_langfuse_env()
    reset_tracing_state()
    os.environ["QAP_RAG_FORCE_NO_LANGFUSE"] = "1"
    os.environ["LANGFUSE_PUBLIC_KEY"] = "harness-public"
    os.environ["LANGFUSE_" + "SECRET_KEY"] = "harness-token"
    os.environ["LANGFUSE_HOST"] = "http://127.0.0.1:9"
    with NetworkGuard() as guard:
        import app.src.rag as rag_pkg

        root = Path(payload["work_root"])
        error = None
        result = None
        try:
            result = _run_happy_query(root)
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
        langfuse_imported = "langfuse" in sys.modules
        return {
            "result": result,
            "error": error,
            "rag_imported": rag_pkg is not None,
            "tracing_enabled": tracing_enabled(),
            "tracer_is_none": get_tracer() is None,
            "client_created": client_created(),
            "langfuse_in_modules": langfuse_imported,
            "network_attempts": list(guard.attempts),
        }


HANDLERS = {
    "env_unset": mode_env_unset,
    "unreachable_host": mode_unreachable_host,
    "no_langfuse": mode_no_langfuse,
}


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        print(f"offline_tracing_harness expected JSON on stdin: {exc}", file=sys.stderr)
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
