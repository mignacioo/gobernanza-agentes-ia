"""Bucle de conversación del agente.

Por cada mensaje del usuario:

1. Pide al gateway las herramientas que este agente puede usar y que enmascare el mensaje:
   el modelo nunca recibe un RUT, correo, teléfono o dirección en claro (#46).
2. Envía el historial y las herramientas al modelo (``LLMProvider``).
3. Si el modelo propone invocaciones, las envía **al gateway** (nunca a Odoo) y devuelve los
   resultados al modelo. Repite hasta que el modelo responda con texto o se alcance el límite
   de rondas (``max_tool_iterations``).

Si el proveedor o el gateway fallan a mitad de un turno, el historial vuelve a como estaba
antes del mensaje: la conversación queda consistente y el usuario puede reintentar.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from agent.gateway_client import GatewayUnavailable, ToolOutcome
from agent.providers import (
    AssistantMessage,
    LLMError,
    LLMProvider,
    Message,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    UserMessage,
)

LIMIT_MESSAGE = (
    "Detuve la tarea porque alcanzó el límite de {limit} rondas de herramientas en un mismo "
    "mensaje. Reformula la solicitud o divídela en pasos más pequeños."
)


class Gateway(Protocol):
    """Lo que el agente necesita del gateway (``GatewayClient`` lo implementa)."""

    async def list_tools(self) -> list[ToolSpec]: ...

    async def mask_text(self, text: str) -> str: ...

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolOutcome: ...


@dataclass(frozen=True)
class ToolExecution:
    """Una invocación hecha en el turno, para mostrarla al usuario."""

    call: ToolCall
    outcome: ToolOutcome


@dataclass(frozen=True)
class AgentReply:
    text: str
    executions: tuple[ToolExecution, ...] = ()
    is_error: bool = False


@dataclass
class Agent:
    provider: LLMProvider
    gateway: Gateway
    system_prompt: str
    max_tool_iterations: int = 5
    history: list[Message] = field(default_factory=list)

    async def ask(self, text: str) -> AgentReply:
        """Procesa un mensaje del usuario y devuelve la respuesta final del turno."""
        checkpoint = len(self.history)
        executions: list[ToolExecution] = []
        try:
            tools = await self.gateway.list_tools()
            self.history.append(UserMessage(await self.gateway.mask_text(text)))
            for _ in range(self.max_tool_iterations):
                response = await self.provider.generate(
                    self.history, tools, system=self.system_prompt
                )
                self.history.append(response.to_message())
                if not response.tool_calls:
                    return AgentReply(response.text or "", tuple(executions))
                executions += await self._run_tools(response.tool_calls)

            message = LIMIT_MESSAGE.format(limit=self.max_tool_iterations)
            self.history.append(AssistantMessage(text=message))
            return AgentReply(message, tuple(executions), is_error=True)
        except (LLMError, GatewayUnavailable) as exc:
            del self.history[checkpoint:]  # el turno no deja rastros a medias
            return AgentReply(str(exc), tuple(executions), is_error=True)

    async def _run_tools(self, calls: Sequence[ToolCall]) -> list[ToolExecution]:
        """Envía cada invocación al gateway y agrega su resultado al historial."""
        executions = []
        for call in calls:
            outcome = await self.gateway.call_tool(call.name, dict(call.arguments))
            self.history.append(
                ToolResultMessage(call=call, content=outcome.content, is_error=outcome.is_error)
            )
            executions.append(ToolExecution(call, outcome))
        return executions
