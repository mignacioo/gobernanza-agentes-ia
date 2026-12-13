"""Proveedores de modelo. ``create_provider`` elige uno según ``LLM_PROVIDER``."""

import os

from agent.providers.base import (
    AssistantMessage,
    LLMError,
    LLMProvider,
    LLMRateLimitError,
    LLMResponse,
    Message,
    OutboundLog,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    UserMessage,
)

PROVIDER_ENV = "LLM_PROVIDER"
SUPPORTED = ("gemini",)


def create_provider(name: str | None = None) -> LLMProvider:
    """Crea el proveedor indicado o el de ``LLM_PROVIDER`` (por defecto, ``gemini``)."""
    name = (name or os.environ.get(PROVIDER_ENV) or "gemini").strip().lower()
    if name == "gemini":
        from agent.providers.gemini import GeminiProvider

        return GeminiProvider()
    raise LLMError(f"{PROVIDER_ENV}={name} no es válido; opciones: {', '.join(SUPPORTED)}")


__all__ = [
    "AssistantMessage",
    "LLMError",
    "LLMProvider",
    "LLMRateLimitError",
    "LLMResponse",
    "Message",
    "OutboundLog",
    "ToolCall",
    "ToolResultMessage",
    "ToolSpec",
    "UserMessage",
    "create_provider",
]
