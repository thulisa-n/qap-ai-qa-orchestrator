"""Licence-class rules for chat models and embedders.

Synthetic tenants may use free-tier Gemini first, then local Ollama.
``licensed_reference`` and ``owner_private`` may use local Ollama only.
Private licence classes never invoke Gemini.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

LicenceClass = Literal["synthetic", "licensed_reference", "owner_private"]
ProviderName = Literal["gemini", "ollama"]

SYNTHETIC: LicenceClass = "synthetic"
LICENSED_REFERENCE: LicenceClass = "licensed_reference"
OWNER_PRIVATE: LicenceClass = "owner_private"

PRIVATE_LICENCE_CLASSES: frozenset[str] = frozenset({LICENSED_REFERENCE, OWNER_PRIVATE})
ALL_LICENCE_CLASSES: frozenset[str] = frozenset(
    {SYNTHETIC, LICENSED_REFERENCE, OWNER_PRIVATE}
)

# Model ids recorded with each index. Switching means re-embedding.
GEMINI_CHAT_MODEL = "gemini-3.5-flash-lite"
OLLAMA_CHAT_MODEL = "llama3.2"
GEMINI_EMBED_MODEL = "models/text-embedding-004"
OLLAMA_EMBED_MODEL = "nomic-embed-text"


@dataclass(frozen=True)
class ModelRef:
    """One allowed model in the provider order for a licence class."""

    provider: ProviderName
    model: str
    kind: Literal["chat", "embed"]

    @property
    def embedder_id(self) -> str:
        return f"{self.provider}:{self.model}"


class ProviderPolicyError(ValueError):
    """Raised when a licence class forbids a provider or the class is unknown."""


def normalise_licence_class(licence_class: str) -> LicenceClass:
    """Return a known licence class or raise ``ProviderPolicyError``."""
    value = (licence_class or "").strip()
    if value not in ALL_LICENCE_CLASSES:
        raise ProviderPolicyError(
            f"Unknown licence class {licence_class!r}. "
            f"Expected one of: {', '.join(sorted(ALL_LICENCE_CLASSES))}."
        )
    return value  # type: ignore[return-value]


def is_private_licence(licence_class: str) -> bool:
    """True for ``licensed_reference`` and ``owner_private``."""
    return normalise_licence_class(licence_class) in PRIVATE_LICENCE_CLASSES


def gemini_allowed(licence_class: str) -> bool:
    """Gemini is allowed only for the synthetic licence class."""
    return normalise_licence_class(licence_class) == SYNTHETIC


def allowed_chat_models(licence_class: str) -> tuple[ModelRef, ...]:
    """Return chat models in fallback order for ``licence_class``."""
    licence = normalise_licence_class(licence_class)
    if licence == SYNTHETIC:
        return (
            ModelRef("gemini", GEMINI_CHAT_MODEL, "chat"),
            ModelRef("ollama", OLLAMA_CHAT_MODEL, "chat"),
        )
    return (ModelRef("ollama", OLLAMA_CHAT_MODEL, "chat"),)


def allowed_embedders(licence_class: str) -> tuple[ModelRef, ...]:
    """Return embedders in fallback order for ``licence_class``."""
    licence = normalise_licence_class(licence_class)
    if licence == SYNTHETIC:
        return (
            ModelRef("gemini", GEMINI_EMBED_MODEL, "embed"),
            ModelRef("ollama", OLLAMA_EMBED_MODEL, "embed"),
        )
    return (ModelRef("ollama", OLLAMA_EMBED_MODEL, "embed"),)


def assert_provider_allowed(licence_class: str, provider: str) -> None:
    """Raise when ``provider`` is not allowed for ``licence_class``.

    Private licence classes can never invoke Gemini, even when a key is set.
    """
    licence = normalise_licence_class(licence_class)
    name = (provider or "").strip().lower()
    if name == "gemini" and licence in PRIVATE_LICENCE_CLASSES:
        raise ProviderPolicyError(
            f"Licence class {licence!r} may only use local Ollama; Gemini is forbidden."
        )
    if name not in {"gemini", "ollama"}:
        raise ProviderPolicyError(
            f"Unknown or paid provider {provider!r}. Only gemini and ollama are configured."
        )
    if name == "gemini" and licence != SYNTHETIC:
        raise ProviderPolicyError(
            f"Licence class {licence!r} may not use Gemini."
        )


def primary_embedder_id(licence_class: str) -> str:
    """Stable embedder id for the first allowed embedder."""
    return allowed_embedders(licence_class)[0].embedder_id
