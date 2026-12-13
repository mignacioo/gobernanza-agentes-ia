"""Conexión del gateway con los servidores MCP propios (downstream).

Al iniciar, lanza cada servidor de ``mcp_servers.yaml`` como subproceso **stdio** y mantiene
abierta una sesión MCP con él. Reexpone sus herramientas con el prefijo del servidor
(``crm.buscar_clientes``).

Reglas:

- Solo se publican herramientas **declaradas** en ``tools`` del YAML. Si un servidor anuncia
  una herramienta no declarada, se ignora y se registra una advertencia (defensa ante
  *tool poisoning*, amenaza GW-08).
- Si un servidor no arranca, el gateway sigue funcionando sin sus herramientas.
- Si un servidor cae o no responde durante una invocación, se lanza
  ``DownstreamUnavailable`` y el gateway responde con un error controlado.
"""

import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import mcp_types as types
from mcp import Client, StdioServerParameters

from common.config import CONFIG_PATH_ENV, SERVER_NAME_ENV, McpServerConfig, McpServersConfig

logger = logging.getLogger(__name__)


def describe_error(exc: BaseException) -> str:
    """Mensaje de la causa real; anyio envuelve los errores en grupos de excepciones."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


class DownstreamUnavailable(Exception):
    """El servidor MCP de destino no está disponible o no respondió."""


@dataclass(frozen=True)
class ToolRoute:
    """Dónde está una herramienta publicada por el gateway."""

    qualified_name: str  # Nombre que ve el agente: "crm.buscar_clientes"
    server_name: str  # Sección del YAML: "crm"
    tool_name: str  # Nombre en el servidor: "buscar_clientes"
    tool: types.Tool  # Definición original (descripción y esquema)


class Downstream:
    """Sesiones MCP con los servidores configurados; se usa con ``async with``."""

    def __init__(
        self,
        config: McpServersConfig,
        config_path: Path,
        *,
        timeout: float = 30.0,
        cwd: Path | None = None,
    ) -> None:
        self._config = config
        self._config_path = config_path.resolve()
        self._timeout = timeout
        self._cwd = cwd or Path.cwd()
        self._stack = AsyncExitStack()
        self._clients: dict[str, Client] = {}
        self.routes: dict[str, ToolRoute] = {}
        # Servidor → motivo, para los que no arrancaron.
        self.failed: dict[str, str] = {}

    async def __aenter__(self) -> Self:
        await self._stack.__aenter__()
        for name, server in self._config.servers.items():
            await self._connect(name, server)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self._stack.__aexit__(exc_type, exc, tb)

    async def _connect(self, name: str, server: McpServerConfig) -> None:
        """Lanza el servidor y registra sus herramientas declaradas."""
        params = StdioServerParameters(
            command=server.command[0],
            args=server.command[1:],
            env={CONFIG_PATH_ENV: str(self._config_path), SERVER_NAME_ENV: name},
            cwd=self._cwd,
        )
        try:
            client = await self._stack.enter_async_context(
                Client(params, read_timeout_seconds=self._timeout)
            )
            offered = (await client.list_tools()).tools
        except Exception as exc:  # El servidor no arrancó: se sigue sin él.
            reason = describe_error(exc)
            logger.error("servidor MCP %s no disponible: %s", name, reason)
            self.failed[name] = f"no arrancó: {reason}"
            return

        self._clients[name] = client
        self._register(name, server, offered)

    def _register(self, name: str, server: McpServerConfig, offered: list[types.Tool]) -> None:
        """Publica solo las herramientas anunciadas que además están declaradas."""
        declared = set(server.tools)
        for tool in offered:
            if tool.name not in declared:
                logger.warning("servidor %s anuncia %s sin declararla: se ignora", name, tool.name)
                continue
            qualified = f"{server.prefix}.{tool.name}"
            self.routes[qualified] = ToolRoute(qualified, name, tool.name, tool)

    def status(self) -> dict[str, str]:
        """Estado de cada servidor: ``ok`` o el motivo por el que no arrancó."""
        return {name: self.failed.get(name, "ok") for name in self._config.servers}

    async def call(self, route: ToolRoute, arguments: dict[str, Any]) -> types.CallToolResult:
        """Invoca la herramienta en su servidor; ``DownstreamUnavailable`` si no responde."""
        client = self._clients.get(route.server_name)
        if client is None:
            raise DownstreamUnavailable(f"el servidor {route.server_name} no está disponible")
        try:
            return await client.call_tool(
                route.tool_name, arguments, read_timeout_seconds=self._timeout
            )
        except Exception as exc:
            logger.error("falló la invocación de %s: %s", route.qualified_name, describe_error(exc))
            raise DownstreamUnavailable(
                f"el servidor {route.server_name} no respondió; intenta más tarde"
            ) from exc
