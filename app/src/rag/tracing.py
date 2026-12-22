"""Optional Langfuse tracing for the RAG answer path.

Tracing activates only when ``LANGFUSE_PUBLIC_KEY``, ``LANGFUSE_SECRET_KEY``,
and ``LANGFUSE_HOST`` are all set. The ``langfuse`` package is optional: a
missing import, an unreachable host, or any SDK error disables tracing for
the rest of the process and never changes answers or refusals.

Private tenants (``licensed_reference`` / ``owner_private``) send metadata
and timings only, unless ``RAG_TRACE_PRIVATE_CONTENT`` is ``1``, ``true``,
or ``yes``.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_PUBLIC_KEY_ENV = "LANGFUSE_PUBLIC_KEY"
_CREDENTIAL_ENV = "LANGFUSE_SECRET_KEY"
_HOST_ENV = "LANGFUSE_HOST"
_PRIVATE_CONTENT_ENV = "RAG_TRACE_PRIVATE_CONTENT"
_FORCE_NO_LANGFUSE_ENV = "QAP_RAG_FORCE_NO_LANGFUSE"

PROBE_TIMEOUT_S = 2.0
_TRUTHY = frozenset({"1", "true", "yes"})
_PRIVATE_LICENCE_CLASSES = frozenset({"licensed_reference", "owner_private"})

_lock = threading.RLock()
_runtime_disabled = False
_client: Any = None
_probe_done = False
_current_session: ContextVar[Any] = ContextVar("qap_rag_trace_session", default=None)


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _truthy(raw: str | None) -> bool:
    return (raw or "").strip().lower() in _TRUTHY


def _keys_present() -> bool:
    return bool(_env(_PUBLIC_KEY_ENV) and _env(_CREDENTIAL_ENV) and _env(_HOST_ENV))


def _force_no_langfuse() -> bool:
    raw = _env(_FORCE_NO_LANGFUSE_ENV).lower()
    return raw in _TRUTHY or raw == "on"


def private_content_allowed(licence_class: str | None) -> bool:
    """Return True when question/answer/chunk text may be sent to Langfuse."""
    if (licence_class or "") not in _PRIVATE_LICENCE_CLASSES:
        return True
    return _truthy(os.getenv(_PRIVATE_CONTENT_ENV))


def tracing_enabled() -> bool:
    """True when keys are set, langfuse can import, and the host was not disabled."""
    try:
        if _runtime_disabled:
            return False
        if not _keys_present():
            return False
        if _force_no_langfuse():
            return False
        return _import_langfuse() is not None
    except Exception:
        logger.debug("Langfuse tracing_enabled check failed; treating as off.")
        return False


def get_tracer() -> Any:
    """Return the Langfuse client, or None when tracing is off."""
    try:
        return _ensure_client()
    except Exception:
        logger.debug("Langfuse get_tracer failed; tracing stays off.")
        _disable_runtime()
        return None


def client_created() -> bool:
    """True when a Langfuse client object currently exists in this process."""
    try:
        return _client is not None
    except Exception:
        return False


def reset_tracing_state() -> None:
    """Clear process state. Used by the offline tracing harness between modes."""
    global _runtime_disabled, _client, _probe_done
    with _lock:
        _runtime_disabled = False
        _client = None
        _probe_done = False
    _current_session.set(None)


class NullTrace:
    """No-op trace used when tracing is off."""

    def finish(self, result: Any = None, *, duration_s: float | None = None) -> None:
        return None

    def bind(self, **metadata: Any) -> None:
        return None


class QueryTrace:
    """Root trace for one RAG query. All SDK calls are swallowed."""

    def __init__(self, client: Any, span: Any, cm: Any, metadata: dict[str, Any]):
        self._client = client
        self._span = span
        self._cm = cm
        self.metadata = dict(metadata)
        self._closed = False

    def bind(self, **metadata: Any) -> None:
        try:
            self.metadata.update({key: value for key, value in metadata.items() if value is not None})
            _safe_span_update(self._span, metadata=dict(self.metadata))
        except Exception:
            logger.debug("Langfuse trace bind failed.")

    def finish(self, result: Any = None, *, duration_s: float | None = None) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            licence_class = str(self.metadata.get("licence_class") or "")
            payload_meta = dict(self.metadata)
            if duration_s is not None:
                payload_meta["duration_ms"] = round(duration_s * 1000.0, 3)
            output = None
            if result is not None:
                refused = bool(getattr(result, "refused", False))
                payload_meta["refused"] = refused
                payload_meta["refusal_reason"] = getattr(result, "refusal_reason", None)
                provider = getattr(result, "provider", None)
                if provider is not None:
                    payload_meta["provider"] = getattr(provider, "name", None)
                    payload_meta["provider_model"] = getattr(provider, "model", None)
                    payload_meta["fallback_used"] = getattr(provider, "fallback_used", None)
                retrieval = getattr(result, "retrieval", None)
                if retrieval is not None:
                    payload_meta["best_score"] = getattr(retrieval, "best_score", None)
                    payload_meta["threshold"] = getattr(retrieval, "threshold", None)
                    payload_meta["embedder"] = getattr(retrieval, "embedder", None)
                citations = getattr(result, "citations", ()) or ()
                payload_meta["citation_count"] = len(citations)
                if private_content_allowed(licence_class):
                    output = {
                        "refused": refused,
                        "refusalReason": getattr(result, "refusal_reason", None),
                        "answer": getattr(result, "answer", None),
                    }
            _safe_span_update(self._span, metadata=payload_meta, output=output)
        except Exception:
            logger.debug("Langfuse trace finish failed.")
        _safe_cm_exit(self._cm)
        _safe_flush(self._client)


@contextmanager
def trace_query(
    *,
    question: str,
    tenant_id: str,
    top_k: int,
    licence_class: str | None = None,
) -> Iterator[NullTrace | QueryTrace]:
    """Open a root query trace, or a no-op when tracing is off."""
    session: NullTrace | QueryTrace = NullTrace()
    token = None
    started = False
    try:
        client = _ensure_client()
        if client is not None:
            metadata = {
                "tenant_id": tenant_id,
                "top_k": top_k,
            }
            if licence_class:
                metadata["licence_class"] = licence_class
            trace_input = None
            if licence_class is None or private_content_allowed(licence_class):
                # Licence class is often unknown until resolve_tenant; omit
                # question text until bind() confirms content is allowed.
                if licence_class is not None:
                    trace_input = {"question": question}
            cm, span = _open_observation(
                client,
                name="rag.query",
                as_type="span",
                metadata=metadata,
                input=trace_input,
            )
            if cm is not None:
                session = QueryTrace(client, span, cm, metadata)
                session._pending_question = question  # type: ignore[attr-defined]
                started = True
    except Exception:
        logger.debug("Langfuse trace_query start failed; continuing without a trace.")
        _disable_runtime()
        session = NullTrace()
        started = False
    token = _current_session.set(session)
    try:
        yield session
    finally:
        try:
            if started and isinstance(session, QueryTrace) and not session._closed:
                session.finish()
        except Exception:
            logger.debug("Langfuse trace_query cleanup failed.")
        if token is not None:
            try:
                _current_session.reset(token)
            except Exception:
                _current_session.set(None)


def bind_trace_context(*, licence_class: str | None = None, **metadata: Any) -> None:
    """Attach tenant licence class (and other metadata) to the active trace."""
    try:
        session = _current_session.get()
        if session is None or isinstance(session, NullTrace):
            return
        payload = dict(metadata)
        if licence_class is not None:
            payload["licence_class"] = licence_class
        session.bind(**payload)
        question = getattr(session, "_pending_question", None)
        if (
            question is not None
            and licence_class is not None
            and private_content_allowed(licence_class)
        ):
            _safe_span_update(getattr(session, "_span", None), input={"question": question})
    except Exception:
        logger.debug("Langfuse bind_trace_context failed.")


def record_span(
    name: str,
    *,
    metadata: dict[str, Any] | None = None,
    input: Any = None,
    output: Any = None,
    licence_class: str | None = None,
) -> None:
    """Record a completed child span. Never raises."""
    cm = None
    try:
        session = _current_session.get()
        if session is None or isinstance(session, NullTrace):
            return
        client = getattr(session, "_client", None)
        if client is None:
            return
        resolved_licence = licence_class or str(
            (getattr(session, "metadata", {}) or {}).get("licence_class") or ""
        )
        safe_input = input if private_content_allowed(resolved_licence) else None
        safe_output = output if private_content_allowed(resolved_licence) else None
        cm, span = _open_observation(
            client,
            name=name,
            as_type="span",
            metadata=metadata,
            input=safe_input,
            output=safe_output,
        )
        if span is not None and safe_output is not None:
            _safe_span_update(span, output=safe_output, metadata=metadata)
    except Exception:
        logger.debug("Langfuse record_span failed.")
        _disable_runtime()
    finally:
        _safe_cm_exit(cm)


@contextmanager
def rag_span(
    name: str,
    *,
    metadata: dict[str, Any] | None = None,
    input: Any = None,
    licence_class: str | None = None,
) -> Iterator[None]:
    """Time a graph node and record a child span. Application errors propagate."""
    started = time.monotonic()
    try:
        yield
    finally:
        try:
            payload = dict(metadata or {})
            payload["duration_ms"] = round((time.monotonic() - started) * 1000.0, 3)
            record_span(
                name,
                metadata=payload,
                input=input,
                licence_class=licence_class,
            )
        except Exception:
            logger.debug("Langfuse rag_span close failed.")


def _import_langfuse() -> Any:
    if _force_no_langfuse():
        return None
    try:
        import langfuse  # optional dependency
    except Exception:
        return None
    return langfuse


def _disable_runtime() -> None:
    global _runtime_disabled, _client
    with _lock:
        _runtime_disabled = True
        _client = None


def _ensure_client() -> Any:
    global _client, _probe_done, _runtime_disabled
    if _runtime_disabled or not _keys_present() or _force_no_langfuse():
        return None
    with _lock:
        if _runtime_disabled:
            return None
        if _client is not None:
            return _client
        if _probe_done and _client is None:
            return None
        host = _env(_HOST_ENV)
        if not _probe_host(host, PROBE_TIMEOUT_S):
            logger.debug("Langfuse host unreachable; disabling tracing for this process.")
            _runtime_disabled = True
            _probe_done = True
            _client = None
            return None
        module = _import_langfuse()
        if module is None:
            _probe_done = True
            return None
        try:
            langfuse_cls = getattr(module, "Langfuse", None)
            if langfuse_cls is None:
                _runtime_disabled = True
                _probe_done = True
                return None
            client = langfuse_cls(
                public_key=_env(_PUBLIC_KEY_ENV),
                secret_key=_env(_CREDENTIAL_ENV),
                host=host,
                timeout=int(PROBE_TIMEOUT_S),
            )
        except Exception:
            logger.debug("Langfuse client construction failed; disabling tracing.")
            _runtime_disabled = True
            _probe_done = True
            _client = None
            return None
        _client = client
        _probe_done = True
        return _client


def _probe_host(host: str, timeout: float) -> bool:
    try:
        hostname, port = _parse_host(host)
        with socket.create_connection((hostname, port), timeout=timeout):
            return True
    except Exception:
        return False


def _parse_host(host: str) -> tuple[str, int]:
    raw = (host or "").strip()
    if not raw:
        raise ValueError("empty Langfuse host")
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urlparse(raw)
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("Langfuse host is missing a hostname")
    if parsed.port is not None:
        port = parsed.port
    elif parsed.scheme == "https":
        port = 443
    else:
        port = 80
    return hostname, port


def _open_observation(client: Any, **kwargs: Any) -> tuple[Any, Any]:
    opener = getattr(client, "start_as_current_observation", None)
    if not callable(opener):
        opener = getattr(client, "start_as_current_span", None)
        kwargs.pop("as_type", None)
    if not callable(opener):
        start_span = getattr(client, "start_span", None)
        if callable(start_span):
            span = start_span(
                name=kwargs.get("name"),
                metadata=kwargs.get("metadata"),
                input=kwargs.get("input"),
                output=kwargs.get("output"),
            )
            return _EndOnly(span), span
        return None, None
    cm = opener(**{key: value for key, value in kwargs.items() if value is not None or key == "name"})
    span = cm.__enter__()
    return cm, span


class _EndOnly:
    def __init__(self, span: Any):
        self._span = span

    def __exit__(self, *exc: object) -> None:
        end = getattr(self._span, "end", None)
        if callable(end):
            end()


def _safe_span_update(span: Any, **kwargs: Any) -> None:
    if span is None:
        return
    try:
        update = getattr(span, "update", None)
        if callable(update):
            update(**{key: value for key, value in kwargs.items() if value is not None})
    except Exception:
        logger.debug("Langfuse span update failed.")


def _safe_cm_exit(cm: Any) -> None:
    if cm is None:
        return
    try:
        cm.__exit__(None, None, None)
    except Exception:
        logger.debug("Langfuse observation close failed.")


def _safe_flush(client: Any) -> None:
    if client is None:
        return
    try:
        flush = getattr(client, "flush", None)
        if callable(flush):
            flush()
    except Exception:
        logger.debug("Langfuse flush failed; disabling further tracing.")
        _disable_runtime()
