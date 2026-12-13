"""Pruebas del registro condicional de herramientas (#29).

Usan un servidor de ejemplo con dos herramientas, ``ping`` y ``eco``, y un cliente MCP real
conectado en el mismo proceso: así se prueba lo que vería el gateway por el protocolo.
"""

from pathlib import Path

import pytest
from mcp import Client

from common.config import ConfigError
from mcp_servers.common import build_server


def ping() -> str:
    """Responde "pong"; sirve para comprobar que el servidor está vivo."""
    return "pong"


def eco(texto: str) -> str:
    """Devuelve el texto recibido."""
    return texto


EXAMPLE_TOOLS = [ping, eco]


def write_config(tmp_path: Path, tools: list[str] | None) -> Path:
    """Escribe un mcp_servers.yaml con el servidor de ejemplo y las herramientas indicadas."""
    tools_line = "" if tools is None else f"    tools: [{', '.join(tools)}]\n"
    path = tmp_path / "mcp_servers.yaml"
    path.write_text(
        "servers:\n"
        "  ejemplo:\n"
        '    command: ["uv", "run", "python", "-m", "mcp_servers.ejemplo"]\n'
        '    prefix: "ejemplo"\n' + tools_line,
        encoding="utf-8",
    )
    return path


async def listed_tools(path: Path) -> list[str]:
    """Nombres que el servidor publica en tools/list."""
    async with Client(build_server("ejemplo", EXAMPLE_TOOLS, path)) as client:
        return sorted(tool.name for tool in (await client.list_tools()).tools)


async def test_enabled_tools_are_listed_and_callable(tmp_path: Path) -> None:
    """Escenario 1 de #9: una herramienta configurada aparece y se puede usar."""
    server = build_server("ejemplo", EXAMPLE_TOOLS, write_config(tmp_path, ["ping", "eco"]))
    async with Client(server) as client:
        names = sorted(tool.name for tool in (await client.list_tools()).tools)
        result = await client.call_tool("eco", {"texto": "hola"})
    assert names == ["eco", "ping"]
    assert not result.is_error
    assert result.content[0].text == "hola"


async def test_tool_not_in_config_is_not_available(tmp_path: Path) -> None:
    """Escenario 2 de #9: una herramienta que no está en la configuración no se lista y
    el intento de usarla se rechaza."""
    server = build_server("ejemplo", EXAMPLE_TOOLS, write_config(tmp_path, ["ping"]))
    async with Client(server) as client:
        names = [tool.name for tool in (await client.list_tools()).tools]
        result = await client.call_tool("eco", {"texto": "hola"})
    assert names == ["ping"]
    assert result.is_error
    assert "eco" in result.content[0].text


@pytest.mark.parametrize("tools", [None, []])
async def test_server_without_tools_exposes_nothing(
    tmp_path: Path, tools: list[str] | None
) -> None:
    """Criterio de seguridad de #9: sin herramientas configuradas no expone ninguna."""
    assert await listed_tools(write_config(tmp_path, tools)) == []


async def test_disable_tool_only_by_editing_config(tmp_path: Path) -> None:
    """Deshabilitar es editar el YAML y reconstruir el servidor, sin cambiar código."""
    path = write_config(tmp_path, ["ping", "eco"])
    assert await listed_tools(path) == ["eco", "ping"]
    write_config(tmp_path, ["ping"])
    assert await listed_tools(path) == ["ping"]


def test_declared_tool_not_implemented_stops_startup(tmp_path: Path) -> None:
    """Una herramienta declarada que el servidor no implementa detiene el arranque."""
    path = write_config(tmp_path, ["ping", "borrar_todo"])
    with pytest.raises(ConfigError, match="el servidor no implementa borrar_todo"):
        build_server("ejemplo", EXAMPLE_TOOLS, path)


def test_server_missing_from_config_stops_startup(tmp_path: Path) -> None:
    """Un servidor sin sección en el YAML no arranca (no hay herramientas por defecto)."""
    with pytest.raises(ConfigError, match=r"no hay una sección servers\.otro"):
        build_server("otro", EXAMPLE_TOOLS, write_config(tmp_path, ["ping"]))


def test_invalid_config_stops_startup(tmp_path: Path) -> None:
    """Escenario 3 de #9: configuración inválida → no arranca y el error indica el campo."""
    path = write_config(tmp_path, ["ping"])
    path.write_text(path.read_text(encoding="utf-8").replace("tools:", "tool:"), encoding="utf-8")
    with pytest.raises(ConfigError, match=r"servers\.ejemplo\.tool: campo desconocido"):
        build_server("ejemplo", EXAMPLE_TOOLS, path)


def test_repeated_implementation_is_rejected(tmp_path: Path) -> None:
    """Dos funciones con el mismo nombre son un error de programación del servidor."""
    with pytest.raises(ValueError, match="implementada dos veces: ping"):
        build_server("ejemplo", [ping, ping], write_config(tmp_path, ["ping"]))
