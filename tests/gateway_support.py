"""Utilidades compartidas por las pruebas del gateway (test_gateway_*.py).

Levantan el gateway real con uvicorn en un hilo, con servidores MCP de ejemplo
(``mcp_servers.ejemplo``) como subprocesos stdio, y un cliente MCP por Streamable HTTP.
"""

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx2
import mcp_types as types
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from gateway.app import create_app
from gateway.settings import GatewaySettings

COMMAND = '["uv", "run", "python", "-m", "mcp_servers.ejemplo"]'

# Dos servidores con el mismo módulo de ejemplo y distinto prefijo y herramientas.
TWO_SERVERS = f"""
servers:
  uno:
    command: {COMMAND}
    prefix: "uno"
    tools: [ping, eco, simular_caida]
  dos:
    command: {COMMAND}
    prefix: "dos"
    tools: [eco]
"""


def write(directory: Path, name: str, content: str) -> Path:
    path = directory / name
    path.write_text(content, encoding="utf-8")
    return path


def _as_path(tmp_path: Path, name: str, value: str | Path) -> Path:
    return value if isinstance(value, Path) else write(tmp_path, name, value)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def running_gateway(tmp_path: Path, mcp_servers: str | Path, policies: str | Path) -> Iterator[str]:
    """Levanta el gateway y devuelve su URL base.

    ``mcp_servers`` y ``policies`` son el contenido YAML (se escribe en ``tmp_path``) o la
    ruta de un archivo existente, por ejemplo la configuración versionada en ``config/``.
    """
    settings = GatewaySettings(
        port=free_port(),
        mcp_servers_path=_as_path(tmp_path, "mcp_servers.yaml", mcp_servers),
        policies_path=_as_path(tmp_path, "policies.yaml", policies),
        downstream_timeout=10,
        db_path=tmp_path / "gateway.db",
        decisions_log_path=tmp_path / "gateway_decisions.jsonl",
    )
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(settings), host="127.0.0.1", port=settings.port, log_level="error"
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        assert time.monotonic() < deadline, "el gateway no arrancó"
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{settings.port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def mcp_client(base_url: str, agent_id: str | None) -> Client:
    """Cliente MCP hacia /mcp, identificado con el encabezado X-Agent-Id."""
    headers = {"X-Agent-Id": agent_id} if agent_id else {}
    http = httpx2.AsyncClient(headers=headers, timeout=30)
    return Client(streamable_http_client(f"{base_url}/mcp", http_client=http))


def text(result: types.CallToolResult) -> str:
    return result.content[0].text
