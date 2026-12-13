"""Proveedor falso con respuestas guionadas: pruebas sin red ni cuota (CI)."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from agent.providers.base import LLMError, LLMResponse, Message, ToolSpec


@dataclass(frozen=True)
class FakeRequest:
    """Lo que recibió el proveedor falso en una llamada, para revisarlo en las pruebas."""

    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...]
    system: str | None


class FakeProvider:
    """Devuelve, en orden, las respuestas indicadas y registra cada solicitud."""

    def __init__(self, responses: Iterable[LLMResponse] = ()) -> None:
        self._responses = list(responses)
        self.requests: list[FakeRequest] = []

    async def generate(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
        *,
        system: str | None = None,
    ) -> LLMResponse:
        self.requests.append(FakeRequest(tuple(messages), tuple(tools), system))
        if not self._responses:
            raise LLMError("FakeProvider: no quedan respuestas guionadas")
        return self._responses.pop(0)
