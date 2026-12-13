"""Interfaz común de los proveedores de modelo (ADR-003).

El agente solo conoce estos tipos y el protocolo ``LLMProvider``. Cambiar de proveedor es
escribir otra implementación, sin modificar el agente.

Una conversación es una lista de mensajes:

- ``UserMessage``: lo que escribe el usuario (ya enmascarado, #46).
- ``AssistantMessage``: la respuesta del modelo, con texto y/o invocaciones de herramientas.
- ``ToolResultMessage``: el resultado de una herramienta, que el agente obtuvo del gateway.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

DEFAULT_OUTBOUND_LOG = Path("logs/llm_outbound.jsonl")


@dataclass(frozen=True)
class ToolSpec:
    """Herramienta que el modelo puede invocar (la que publica el gateway)."""

    name: str
    description: str
    input_schema: Mapping[str, Any]


@dataclass(frozen=True)
class ToolCall:
    """Invocación de herramienta propuesta por el modelo."""

    name: str
    arguments: Mapping[str, Any]
    id: str | None = None


@dataclass(frozen=True)
class UserMessage:
    text: str


@dataclass(frozen=True)
class AssistantMessage:
    text: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    # Contenido original del proveedor. Se reenvía tal cual en el turno siguiente porque
    # algunos modelos exigen datos propios (por ejemplo, la firma de razonamiento de Gemini).
    raw: Any = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class ToolResultMessage:
    call: ToolCall
    content: str
    is_error: bool = False


Message = UserMessage | AssistantMessage | ToolResultMessage


@dataclass(frozen=True)
class LLMResponse:
    """Respuesta del modelo: texto, invocaciones de herramientas o ambas."""

    text: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    raw: Any = field(default=None, compare=False, repr=False)

    def to_message(self) -> AssistantMessage:
        """Mensaje para agregar al historial de la conversación."""
        return AssistantMessage(text=self.text, tool_calls=self.tool_calls, raw=self.raw)


class LLMError(Exception):
    """El proveedor no pudo generar la respuesta. El mensaje es apto para el usuario."""


class LLMRateLimitError(LLMError):
    """Se agotó la cuota o el límite de solicitudes del plan."""


class LLMProvider(Protocol):
    """Lo único que el agente necesita de un proveedor de modelo."""

    async def generate(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
        *,
        system: str | None = None,
    ) -> LLMResponse: ...


class OutboundLog:
    """Registro de todo lo que se envía al modelo (RS-DAT-02): una línea JSON por solicitud.

    Permite auditar que no salió ningún dato sensible en claro (RS-DAT-01).
    """

    def __init__(self, path: str | Path = DEFAULT_OUTBOUND_LOG) -> None:
        self.path = Path(path)

    def record(self, provider: str, model: str, payload: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": datetime.now(UTC).isoformat(),
            "provider": provider,
            "model": model,
            **payload,
        }
        with self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
