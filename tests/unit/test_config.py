"""Pruebas de la carga y validación de config/mcp_servers.yaml."""

from pathlib import Path

import pytest

from common.config import (
    DEFAULT_MCP_SERVERS_PATH,
    ConfigError,
    McpServersConfig,
    check_declared_tools,
    load_mcp_servers_config,
)

VALID = """
servers:
  crm:
    command: ["uv", "run", "python", "-m", "mcp_servers.crm"]
    prefix: "crm"
    tools: [buscar_clientes, obtener_cliente]
"""


def write(tmp_path: Path, content: str) -> Path:
    """Escribe un YAML temporal y devuelve su ruta."""
    path = tmp_path / "mcp_servers.yaml"
    path.write_text(content, encoding="utf-8")
    return path


def test_repository_config_is_valid() -> None:
    """El archivo versionado en config/ carga sin errores y tiene los dos servidores."""
    config = load_mcp_servers_config(DEFAULT_MCP_SERVERS_PATH)
    assert set(config.servers) == {"crm", "facturacion"}
    assert "facturacion.consultar_facturas" in config.servers["facturacion"].qualified_tools()


def test_valid_config_returns_typed_objects(tmp_path: Path) -> None:
    """Una configuración válida devuelve objetos tipados con los nombres que ve el agente."""
    config = load_mcp_servers_config(write(tmp_path, VALID))
    assert isinstance(config, McpServersConfig)
    crm = config.servers["crm"]
    assert crm.command[-1] == "mcp_servers.crm"
    assert crm.qualified_tools() == ["crm.buscar_clientes", "crm.obtener_cliente"]


def test_server_without_tools_exposes_nothing(tmp_path: Path) -> None:
    """Criterio de seguridad de #9: un servidor sin herramientas no expone ninguna."""
    content = """
servers:
  crm:
    command: ["uv", "run", "python", "-m", "mcp_servers.crm"]
    prefix: "crm"
"""
    config = load_mcp_servers_config(write(tmp_path, content))
    assert config.servers["crm"].tools == []
    assert config.servers["crm"].qualified_tools() == []


@pytest.mark.parametrize(
    "command",
    [
        '["npx", "-y", "@modelcontextprotocol/server-filesystem", "/"]',
        '["uv", "run", "python", "-m", "otro_paquete.servidor"]',
        '["uv", "run", "python", "servidor.py"]',
        '["bash", "-c", "python -m mcp_servers.crm"]',
        '["uv", "run", "python", "-m", "mcp_servers"]',
    ],
)
def test_third_party_server_is_rejected(tmp_path: Path, command: str) -> None:
    """Criterio de seguridad de #9: un servidor de terceros se rechaza (RS-MCP-01)."""
    content = f"""
servers:
  externo:
    command: {command}
    prefix: "externo"
    tools: [leer]
"""
    with pytest.raises(ConfigError, match="servers.externo.command: solo se permiten"):
        load_mcp_servers_config(write(tmp_path, content))


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        # Campo desconocido (error de tipeo "tool" en vez de "tools").
        (VALID.replace("tools:", "tool:"), "servers.crm.tool: campo desconocido"),
        # Falta un campo obligatorio.
        (VALID.replace('    prefix: "crm"\n', ""), "servers.crm.prefix: falta este campo"),
        # Tipo incorrecto: tools debe ser una lista.
        (
            VALID.replace("[buscar_clientes, obtener_cliente]", "buscar_clientes"),
            "debe ser una lista",
        ),
        # Nombre de herramienta con formato inválido (el punto separa prefijo y herramienta).
        (VALID.replace("obtener_cliente", "obtener.cliente"), "servers.crm.tools.1: formato"),
        # Herramienta repetida.
        (VALID.replace("obtener_cliente", "buscar_clientes"), "herramientas repetidas"),
        # Campo desconocido en la raíz.
        (VALID + "extra: 1\n", "extra: campo desconocido"),
    ],
)
def test_invalid_config_gives_readable_error(tmp_path: Path, content: str, expected: str) -> None:
    """Criterio de #28: una configuración inválida produce un error que indica el campo."""
    with pytest.raises(ConfigError) as caught:
        load_mcp_servers_config(write(tmp_path, content))
    assert str(caught.value).startswith(f"{tmp_path / 'mcp_servers.yaml'}: configuración inválida")
    assert expected in str(caught.value)


def test_repeated_prefix_is_rejected(tmp_path: Path) -> None:
    """Dos servidores con el mismo prefijo darían nombres de herramienta ambiguos."""
    content = (
        VALID
        + """
  otro:
    command: ["uv", "run", "python", "-m", "mcp_servers.invoicing"]
    prefix: "crm"
"""
    )
    with pytest.raises(ConfigError, match="prefijos repetidos entre servidores: crm"):
        load_mcp_servers_config(write(tmp_path, content))


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("servers: [crm", "no es un YAML válido"),
        ("", "servers: falta este campo"),
    ],
)
def test_broken_or_empty_file(tmp_path: Path, content: str, expected: str) -> None:
    """Un YAML roto o vacío también da un error legible, no una traza de Python."""
    with pytest.raises(ConfigError, match=expected):
        load_mcp_servers_config(write(tmp_path, content))


def test_missing_file(tmp_path: Path) -> None:
    """Si el archivo no existe, el error lo dice con su ruta."""
    with pytest.raises(ConfigError, match="no existe el archivo"):
        load_mcp_servers_config(tmp_path / "no_existe.yaml")


def test_check_declared_tools_detects_missing_implementation(tmp_path: Path) -> None:
    """Una herramienta declarada que el servidor no implementa detiene el arranque."""
    crm = load_mcp_servers_config(write(tmp_path, VALID)).servers["crm"]
    check_declared_tools("crm", crm, ["buscar_clientes", "obtener_cliente", "otra"])
    with pytest.raises(ConfigError, match="servers.crm.tools: el servidor no implementa obtener"):
        check_declared_tools("crm", crm, ["buscar_clientes"])
