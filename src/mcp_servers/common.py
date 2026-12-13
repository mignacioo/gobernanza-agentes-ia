"""Construcción de servidores MCP con registro condicional de herramientas.

Cada servidor MCP propio (CRM, facturación) implementa sus herramientas como funciones y
llama a ``build_server`` con todas ellas. Solo se registran las que aparecen en ``tools`` de su
sección en ``config/mcp_servers.yaml``; el resto no se lista ni se puede invocar
(denegación por defecto, RS-POL-01). Así, habilitar o deshabilitar una herramienta es editar
el YAML y reiniciar, sin tocar código.

Uso en un servidor::

    def buscar_clientes(texto: str) -> list[dict]: ...

    server = build_server("crm", [buscar_clientes, obtener_cliente, ...])
    server.run()  # stdio: lo lanza el gateway como subproceso
"""

import os
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from common.config import (
    CONFIG_PATH_ENV,
    DEFAULT_MCP_SERVERS_PATH,
    ConfigError,
    check_declared_tools,
    load_mcp_servers_config,
)

ToolFunction = Callable[..., Any]


def build_server(
    server_name: str,
    tools: Iterable[ToolFunction],
    config_path: str | Path | None = None,
) -> MCPServer:
    """Crea el servidor ``server_name`` y registra solo las herramientas habilitadas.

    - ``tools``: todas las funciones que el servidor implementa; el nombre de la herramienta
      es el de la función (``__name__``).
    - Falla con ``ConfigError`` si la configuración es inválida, si el servidor no aparece en
      ella o si declara una herramienta que el servidor no implementa.
    - ``config_path``: si no se indica, usa ``MCP_SERVERS_CONFIG`` (la define el gateway) o
      ``config/mcp_servers.yaml``.
    """
    if config_path is None:
        config_path = os.environ.get(CONFIG_PATH_ENV, DEFAULT_MCP_SERVERS_PATH)
    config = load_mcp_servers_config(config_path)
    server_config = config.servers.get(server_name)
    if server_config is None:
        raise ConfigError(f"{config_path}: no hay una sección servers.{server_name}")

    available = _index_by_name(tools)
    check_declared_tools(server_name, server_config, available)

    server = MCPServer(name=server_name)
    for tool_name in server_config.tools:
        server.add_tool(available[tool_name], name=tool_name)
    return server


def _index_by_name(tools: Iterable[ToolFunction]) -> dict[str, ToolFunction]:
    """Indexa las funciones por nombre; un nombre repetido es un error de programación."""
    index: dict[str, ToolFunction] = {}
    for function in tools:
        name = function.__name__
        if name in index:
            raise ValueError(f"herramienta implementada dos veces: {name}")
        index[name] = function
    return index
