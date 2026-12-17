"""Embedding factories chosen by ``provider_policy``.

Synthetic tenants try ``GoogleGenerativeAIEmbeddings`` first and fall back to
``OllamaEmbeddings``. Private tenants (``licensed_reference``,
``owner_private``) only ever construct Ollama embedders, so Gemini is never
called for them.
"""

from __future__ import annotations

import logging
from typing import Callable, Sequence

from langchain_core.embeddings import Embeddings

from app.src.rag.provider_policy import (
    GEMINI_EMBED_MODEL,
    OLLAMA_EMBED_MODEL,
    ModelRef,
    ProviderPolicyError,
    allowed_embedders,
    assert_provider_allowed,
    gemini_allowed,
    is_private_licence,
    normalise_licence_class,
)

logger = logging.getLogger(__name__)

GeminiFactory = Callable[[str], Embeddings]
OllamaFactory = Callable[[str], Embeddings]


class EmbeddingProviderError(RuntimeError):
    """Raised when every allowed embedder failed."""


class FallbackEmbeddings(Embeddings):
    """Try embedders in order; move on after failure."""

    def __init__(
        self,
        embedders: Sequence[tuple[ModelRef, Embeddings]],
        *,
        licence_class: str,
    ):
        if not embedders:
            raise EmbeddingProviderError("No embedders configured.")
        self._embedders = list(embedders)
        self.licence_class = normalise_licence_class(licence_class)
        self.last_embedder_id: str | None = None
        self.fallback_used = False
        self.call_count = 0

    @property
    def embedder_ids(self) -> tuple[str, ...]:
        return tuple(ref.embedder_id for ref, _embedder in self._embedders)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        return self._call(lambda embedder: embedder.embed_documents(texts))

    def embed_query(self, text: str) -> list[float]:
        return self._call(lambda embedder: embedder.embed_query(text))

    def _call(self, operation):
        errors: list[str] = []
        for index, (ref, embedder) in enumerate(self._embedders):
            assert_provider_allowed(self.licence_class, ref.provider)
            try:
                result = operation(embedder)
            except Exception as exc:  # noqa: BLE001 - provider fallback boundary
                errors.append(f"{ref.embedder_id}: {exc}")
                logger.debug(
                    "Embedder %s failed for licence_class=%s: %s",
                    ref.embedder_id,
                    self.licence_class,
                    exc,
                )
                continue
            self.last_embedder_id = ref.embedder_id
            self.fallback_used = index > 0
            self.call_count += 1
            return result
        detail = "; ".join(errors) if errors else "no embedders tried"
        raise EmbeddingProviderError(
            f"No allowed embedder worked for licence_class={self.licence_class!r}: {detail}"
        )


def _default_gemini_factory(model: str) -> Embeddings:
    from langchain_google_genai import GoogleGenerativeAIEmbeddings

    return GoogleGenerativeAIEmbeddings(model=model)


def _default_ollama_factory(model: str) -> Embeddings:
    from langchain_ollama import OllamaEmbeddings

    return OllamaEmbeddings(model=model)


def build_embeddings(
    licence_class: str,
    *,
    gemini_factory: GeminiFactory | None = None,
    ollama_factory: OllamaFactory | None = None,
    gemini_model: str = GEMINI_EMBED_MODEL,
    ollama_model: str = OLLAMA_EMBED_MODEL,
) -> FallbackEmbeddings:
    """Build the ordered embedder chain for ``licence_class``.

    Private licence classes never construct a Gemini client. Synthetic tenants
    get Gemini then Ollama; a failure on Gemini moves to Ollama at call time.
    """
    licence = normalise_licence_class(licence_class)
    make_gemini = gemini_factory or _default_gemini_factory
    make_ollama = ollama_factory or _default_ollama_factory
    chain: list[tuple[ModelRef, Embeddings]] = []

    for ref in allowed_embedders(licence):
        assert_provider_allowed(licence, ref.provider)
        if ref.provider == "gemini":
            if is_private_licence(licence) or not gemini_allowed(licence):
                raise ProviderPolicyError(
                    f"Refusing to construct Gemini embeddings for licence_class={licence!r}."
                )
            model = gemini_model if ref.model == GEMINI_EMBED_MODEL else ref.model
            chain.append((ModelRef("gemini", model, "embed"), make_gemini(model)))
        elif ref.provider == "ollama":
            model = ollama_model if ref.model == OLLAMA_EMBED_MODEL else ref.model
            chain.append((ModelRef("ollama", model, "embed"), make_ollama(model)))
        else:
            raise ProviderPolicyError(f"Unsupported embedder provider {ref.provider!r}.")

    if not chain:
        raise EmbeddingProviderError(f"No embedders for licence_class={licence!r}.")
    if is_private_licence(licence) and any(ref.provider == "gemini" for ref, _ in chain):
        raise ProviderPolicyError(
            f"Private licence class {licence!r} must never include Gemini embedders."
        )
    return FallbackEmbeddings(chain, licence_class=licence)
