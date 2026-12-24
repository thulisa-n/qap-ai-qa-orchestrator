"""Chat provider fallback for the answer graph.

Synthetic tenants try free-tier Gemini (``gemini-3.5-flash-lite``) then local
Ollama. Private tenants (``licensed_reference``, ``owner_private``) use Ollama
only and never construct or call Gemini, even when a key is set and even when
Ollama fails.

Fallback moves on after HTTP 429, 5xx, timeout, or "not configured". A paid or
unknown provider setting is a start-up error. If every allowed provider fails,
callers receive ``ChatProviderError`` and must refuse with
``no_provider_available`` — never an uncited answer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Protocol, Sequence

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from app.src.rag.provider_policy import (
    GEMINI_CHAT_MODEL,
    OLLAMA_CHAT_MODEL,
    ModelRef,
    ProviderPolicyError,
    allowed_chat_models,
    assert_provider_allowed,
    gemini_allowed,
    is_private_licence,
    normalise_licence_class,
    ollama_chat_model,
)

logger = logging.getLogger(__name__)


class SupportsChatInvoke(Protocol):
    def invoke(self, messages: Sequence[BaseMessage] | str, **kwargs: Any) -> Any: ...


ChatFactory = Callable[[str], SupportsChatInvoke]

# Only free-tier Gemini and local Ollama exist in this codebase.
ALLOWED_PROVIDER_NAMES: frozenset[str] = frozenset({"gemini", "ollama"})


class ChatProviderError(RuntimeError):
    """Raised when every allowed chat provider failed."""


class ProviderConfigError(RuntimeError):
    """Raised at start-up when a paid or unknown provider is configured."""


@dataclass(frozen=True)
class ChatCallResult:
    """Text returned by one successful provider attempt."""

    text: str
    provider: str
    model: str
    fallback_used: bool


@dataclass
class FallbackChat:
    """Try chat models in policy order; move on after transient failures."""

    models: list[tuple[ModelRef, SupportsChatInvoke]]
    licence_class: str
    last_provider: str | None = None
    last_model: str | None = None
    fallback_used: bool = False
    call_count: int = 0
    attempted: list[str] | None = None

    def __post_init__(self) -> None:
        if self.attempted is None:
            self.attempted = []
        if not self.models:
            raise ChatProviderError("No chat models configured.")
        self.licence_class = normalise_licence_class(self.licence_class)

    @property
    def provider_ids(self) -> tuple[str, ...]:
        return tuple(f"{ref.provider}:{ref.model}" for ref, _model in self.models)

    def invoke(self, messages: Sequence[BaseMessage] | str) -> ChatCallResult:
        """Call the first working allowed provider; raise if all fail."""
        prompt = _as_messages(messages)
        errors: list[str] = []
        if self.attempted is None:
            self.attempted = []
        for index, (ref, model) in enumerate(self.models):
            assert_provider_allowed(self.licence_class, ref.provider)
            self.attempted.append(f"{ref.provider}:{ref.model}")
            try:
                response = model.invoke(prompt)
            except Exception as exc:  # noqa: BLE001 - provider fallback boundary
                # Move on after 429, 5xx, timeout, or not configured only.
                if not is_fallback_error(exc):
                    raise
                errors.append(f"{ref.provider}:{ref.model}: {exc}")
                logger.debug(
                    "Chat provider %s:%s failed for licence_class=%s: %s",
                    ref.provider,
                    ref.model,
                    self.licence_class,
                    exc,
                )
                continue
            text = _message_text(response)
            self.last_provider = ref.provider
            self.last_model = ref.model
            self.fallback_used = index > 0
            self.call_count += 1
            return ChatCallResult(
                text=text,
                provider=ref.provider,
                model=ref.model,
                fallback_used=self.fallback_used,
            )
        detail = "; ".join(errors) if errors else "no providers tried"
        raise ChatProviderError(
            f"No allowed chat provider worked for licence_class="
            f"{self.licence_class!r}: {detail}"
        )


def validate_provider_setting(provider: str) -> str:
    """Reject paid or unknown providers at start-up. No paid provider exists."""
    name = (provider or "").strip().lower()
    if name not in ALLOWED_PROVIDER_NAMES:
        raise ProviderConfigError(
            f"Unknown or paid provider {provider!r}. "
            "Only free-tier gemini and local ollama are configured; "
            "no paid provider exists in the code."
        )
    return name


def is_fallback_error(exc: BaseException) -> bool:
    """True for 429, 5xx, timeout, or not-configured failures."""
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    status = _status_code(exc)
    if status == 429:
        return True
    if status is not None and 500 <= status <= 599:
        return True
    message = str(exc).lower()
    markers = (
        "timeout",
        "timed out",
        "not configured",
        "api key",
        "apikey",
        "not found",
        "connection refused",
        "connect error",
        "unavailable",
        "rate limit",
        "resource exhausted",
        "429",
        "500",
        "502",
        "503",
        "504",
    )
    return any(marker in message for marker in markers)


def _status_code(exc: BaseException) -> int | None:
    for attr in ("status_code", "code", "http_status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    response = getattr(exc, "response", None)
    if response is not None:
        value = getattr(response, "status_code", None)
        if isinstance(value, int):
            return value
    return None


def _as_messages(messages: Sequence[BaseMessage] | str) -> list[BaseMessage]:
    if isinstance(messages, str):
        return [HumanMessage(content=messages)]
    return list(messages)


def _message_text(response: Any) -> str:
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
            else:
                text = getattr(item, "text", None)
                if text is not None:
                    parts.append(str(text))
        return "".join(parts)
    return str(content)


def _default_gemini_factory(model: str) -> SupportsChatInvoke:
    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI(model=model)


def _default_ollama_factory(model: str) -> SupportsChatInvoke:
    from langchain_ollama import ChatOllama

    # Native Ollama JSON mode constrains local models to syntactically valid JSON.
    return ChatOllama(model=model, format="json")


def build_chat(
    licence_class: str,
    *,
    gemini_factory: ChatFactory | None = None,
    ollama_factory: ChatFactory | None = None,
    gemini_model: str = GEMINI_CHAT_MODEL,
    ollama_model: str | None = None,
) -> FallbackChat:
    """Build the ordered chat chain for ``licence_class``.

    Private licence classes never construct a Gemini client.
    """
    licence = normalise_licence_class(licence_class)
    make_gemini = gemini_factory or _default_gemini_factory
    make_ollama = ollama_factory or _default_ollama_factory
    resolved_ollama = ollama_model if ollama_model is not None else ollama_chat_model()
    chain: list[tuple[ModelRef, SupportsChatInvoke]] = []

    for ref in allowed_chat_models(licence):
        assert_provider_allowed(licence, ref.provider)
        if ref.provider == "gemini":
            if is_private_licence(licence) or not gemini_allowed(licence):
                raise ProviderPolicyError(
                    f"Refusing to construct Gemini chat for licence_class={licence!r}."
                )
            model_name = gemini_model if ref.model == GEMINI_CHAT_MODEL else ref.model
            chain.append((ModelRef("gemini", model_name, "chat"), make_gemini(model_name)))
        elif ref.provider == "ollama":
            # Policy lists the configured Ollama chat slot (default or env).
            # Honour an explicit build_chat override when provided.
            configured = ollama_chat_model()
            if ref.model in {OLLAMA_CHAT_MODEL, configured}:
                model_name = resolved_ollama
            else:
                model_name = ref.model
            chain.append((ModelRef("ollama", model_name, "chat"), make_ollama(model_name)))
        else:
            raise ProviderConfigError(
                f"Unknown or paid provider {ref.provider!r}. "
                "No paid provider exists in the code."
            )

    if not chain:
        raise ChatProviderError(f"No chat models for licence_class={licence!r}.")
    if is_private_licence(licence) and any(ref.provider == "gemini" for ref, _ in chain):
        raise ProviderPolicyError(
            f"Private licence class {licence!r} must never include Gemini chat models."
        )
    return FallbackChat(models=chain, licence_class=licence)


def system_and_human(system: str, human: str) -> list[BaseMessage]:
    """Convenience message pair for the answer node."""
    return [SystemMessage(content=system), HumanMessage(content=human)]
