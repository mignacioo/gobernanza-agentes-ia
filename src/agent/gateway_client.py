"""Cliente MCP del agente hacia el gateway (Streamable HTTP en ``/mcp``).

Es la única conexión del agente con las herramientas: no habla con los servidores MCP ni con
Odoo (RS-GW-01). Se identifica con el encabezado ``X-Agent-Id`` en cada solicitud.

Además usa ``POST /api/mask`` del mismo gateway para enmascarar el mensaje del usuario antes de
enviarlo al modelo (#46).
"""

import json
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Self
from urllib.parse import urljoin

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from agent.providers import ToolSpec


class GatewayUnavailable(Exception):
    """No se pudo conectar con el gateway o dejó de responder."""


@dataclass(frozen=True)
class ToolOutcome:
    """Resultado de una invocación hecha a través del gateway."""

    content: str
    is_error: bool
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def risk(self) -> str | None:
        return self.meta.get("gobernanza/riesgo")


class GatewayClient:
    """Sesión MCP con el gateway; se usa con ``async with``."""

    def __init__(
        self, url: str, agent_id: str, *, header: str = "X-Agent-Id", timeout: float = 60.0
    ) -> None:
        self.url = url
        self.mask_url = urljoin(url, "/api/mask")
        self._http = httpx2.AsyncClient(headers={header: agent_id}, timeout=timeout)
        self._client = Client(streamable_http_client(url, http_client=self._http))

    async def __aenter__(self) -> Self:
        try:
            await self._client.__aenter__()
        except Exception as exc:
            await self._http.aclose()
            raise GatewayUnavailable(
                f"No se pudo conectar con el gateway en {self.url}. "
                "¿Está en ejecución (uv run python -m gateway)?"
            ) from exc
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            await self._client.__aexit__(exc_type, exc, tb)
        finally:
            await self._http.aclose()

    async def list_tools(self) -> list[ToolSpec]:
        """Herramientas que el gateway expone a este agente (según su política)."""
        try:
            tools = (await self._client.list_tools()).tools
        except Exception as exc:
            raise GatewayUnavailable("El gateway no respondió al listar herramientas.") from exc
        return [ToolSpec(tool.name, tool.description or "", tool.input_schema) for tool in tools]

    async def mask_text(self, text: str) -> str:
        """Texto con los datos sensibles reemplazados por tokens (RS-DAT-01).

        Si el gateway no responde, lanza ``GatewayUnavailable``: el mensaje no se envía al
        modelo sin enmascarar.
        """
        try:
            response = await self._http.post(self.mask_url, json={"text": text})
            response.raise_for_status()
            return str(response.json()["text"])
        except Exception as exc:
            raise GatewayUnavailable("El gateway no pudo enmascarar el mensaje.") from exc

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        try:
            result = await self._client.call_tool(name, arguments)
        except Exception as exc:
            raise GatewayUnavailable(f"El gateway no respondió al invocar {name}.") from exc
        return ToolOutcome(
            content=_text(result.content),
            is_error=bool(result.is_error),
            meta=dict(result.meta or {}),
        )


def _text(content: list[Any]) -> str:
    """Une el contenido de texto del resultado; lo que no es texto se serializa en JSON."""
    parts = []
    for item in content:
        text = getattr(item, "text", None)
        parts.append(text if text is not None else json.dumps(item.model_dump(mode="json")))
    return "\n".join(parts)
