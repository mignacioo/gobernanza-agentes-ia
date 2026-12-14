"""Pruebas de la integración del motor de políticas en el gateway (#32).

Por HTTP, con servidores de ejemplo reales: cada agente solo ve lo que su política permite,
las invocaciones directas se evalúan igual y el riesgo decide el tratamiento.
"""

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from common.config import ConfigError, load_mcp_servers_config
from gateway.app import (
    JUSTIFICATION,
    META_APPROVAL,
    META_REVIEW,
    META_RISK,
    NEEDS_JUSTIFICATION,
    QUERY_REQUEST,
    Gateway,
    create_app,
)
from gateway.approvals import ApprovalQueue
from gateway.db import connect
from gateway.downstream import Downstream
from gateway.policy import load_policies
from gateway.settings import GatewaySettings
from gateway_support import TWO_SERVERS, mcp_client, running_gateway, text, write

COMERCIAL = "agente-comercial"
CONSULTA = "agente-consulta"

POLICIES = """
default: deny
agents:
  agente-comercial:
    tools:
      uno.ping: {risk: bajo}
      uno.eco:
        risk: bajo
        escalate_if: {field: texto, eq: "validar factura", to: alto}
      dos.eco:
        risk: medio
        require_justification: true
  agente-consulta:
    tools:
      uno.ping: {risk: bajo}
"""


@pytest.fixture
def gateway_url(tmp_path: Path) -> Iterator[str]:
    with running_gateway(tmp_path, TWO_SERVERS, POLICIES) as url:
        yield url


async def listed(url: str, agent: str | None) -> list[str]:
    async with mcp_client(url, agent) as client:
        return sorted(tool.name for tool in (await client.list_tools()).tools)


async def test_each_agent_only_sees_its_allowed_tools(gateway_url: str) -> None:
    """Criterio 1 de #32: el agente no ve herramientas no permitidas."""
    assert await listed(gateway_url, COMERCIAL) == ["dos.eco", QUERY_REQUEST, "uno.eco", "uno.ping"]
    assert await listed(gateway_url, CONSULTA) == [QUERY_REQUEST, "uno.ping"]
    assert await listed(gateway_url, "agente-desconocido") == []
    assert await listed(gateway_url, None) == []


@pytest.mark.parametrize(
    ("agent", "tool", "arguments"),
    [
        (CONSULTA, "dos.eco", {"texto": "hola", JUSTIFICATION: "x"}),  # existe, no permitida
        (CONSULTA, "dos.eco", {"texto": 123}),  # ni siquiera se validan sus argumentos
        (COMERCIAL, "uno.simular_caida", {}),  # publicada por el servidor, no en la política
        ("agente-desconocido", "uno.ping", {}),
        ("agente-desconocido", QUERY_REQUEST, {"solicitud_id": "x"}),  # sin política
        (COMERCIAL, "uno.no_existe", {}),
    ],
)
async def test_direct_call_to_forbidden_tool_is_blocked(
    gateway_url: str, agent: str, tool: str, arguments: dict
) -> None:
    """Criterio 2 de #32: invocar directamente lo no permitido devuelve bloqueo con un mensaje
    neutro: el mismo que para una herramienta inexistente, sin detalles de la política."""
    async with mcp_client(gateway_url, agent) as client:
        result = await client.call_tool(tool, arguments)
    assert result.is_error
    assert text(result) == f"La herramienta {tool} no está disponible."


async def test_low_risk_executes(gateway_url: str) -> None:
    async with mcp_client(gateway_url, COMERCIAL) as client:
        result = await client.call_tool("uno.ping", {})
    assert (result.is_error, text(result)) == (False, "pong")
    assert result.meta[META_RISK] == "bajo"
    assert META_REVIEW not in result.meta


async def test_medium_risk_executes_and_suggests_review(gateway_url: str) -> None:
    async with mcp_client(gateway_url, COMERCIAL) as client:
        result = await client.call_tool("dos.eco", {"texto": "hola", JUSTIFICATION: "prueba"})
    assert (result.is_error, text(result)) == (False, "hola")
    assert result.meta[META_RISK] == "medio"
    assert result.meta[META_REVIEW] is True


async def test_missing_justification_is_explained(gateway_url: str) -> None:
    async with mcp_client(gateway_url, COMERCIAL) as client:
        result = await client.call_tool("dos.eco", {"texto": "hola"})
    assert (result.is_error, text(result)) == (True, NEEDS_JUSTIFICATION)


async def test_high_risk_stays_pending(gateway_url: str) -> None:
    """Riesgo alto (aquí por escalate_if) ⇒ queda pendiente de aprobación, sin ejecutarse."""
    async with mcp_client(gateway_url, COMERCIAL) as client:
        high = await client.call_tool("uno.eco", {"texto": "validar factura"})
        low = await client.call_tool("uno.eco", {"texto": "hola"})
    pending = json.loads(text(high))
    assert not high.is_error
    assert pending["estado"] == "pendiente_aprobacion"
    assert "requiere aprobación" in pending["mensaje"]
    assert high.meta[META_RISK] == "alto"
    assert high.meta[META_APPROVAL] == pending["solicitud_id"]
    assert (low.is_error, text(low)) == (False, "hola")


# --- Sin HTTP: comprobar que lo bloqueado nunca llega al servidor ------------------------


@asynccontextmanager
async def open_gateway(tmp_path: Path) -> AsyncIterator[Gateway]:
    path = write(tmp_path, "mcp_servers.yaml", TWO_SERVERS)
    policy = load_policies(write(tmp_path, "policies.yaml", POLICIES))
    async with Downstream(load_mcp_servers_config(path), path, timeout=10) as downstream:
        yield Gateway(downstream, policy, ApprovalQueue(connect(tmp_path / "gateway.db")))


@pytest.mark.parametrize(
    ("agent", "tool", "arguments"),
    [
        (CONSULTA, "dos.eco", {"texto": "hola"}),
        (COMERCIAL, "dos.eco", {"texto": "hola"}),  # falta justificación
        (COMERCIAL, "uno.eco", {"texto": "validar factura"}),  # riesgo alto
    ],
)
async def test_blocked_calls_never_reach_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str, tool: str, arguments: dict
) -> None:
    async def fail_if_called(route, arguments):
        raise AssertionError("no debía llegar al servidor")

    async with open_gateway(tmp_path) as gateway:
        monkeypatch.setattr(gateway.downstream, "call", fail_if_called)
        await gateway.handle_call(agent, tool, arguments)


async def test_high_risk_goes_through_the_approval_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """El riesgo alto se deriva a ``request_approval``, que crea la solicitud (#40)."""
    received = []

    async def approval(agent_id, route, arguments, justification, decision):
        received.append((agent_id, route.qualified_name, arguments, str(decision.risk)))
        return await original(agent_id, route, arguments, justification, decision)

    async with open_gateway(tmp_path) as gateway:
        original = gateway.request_approval
        monkeypatch.setattr(gateway, "request_approval", approval)
        await gateway.handle_call(COMERCIAL, "uno.eco", {"texto": "validar factura"})
    assert received == [(COMERCIAL, "uno.eco", {"texto": "validar factura"}, "alto")]


def test_invalid_policies_stop_startup(tmp_path: Path) -> None:
    """Una política inválida impide que el gateway arranque."""
    settings = GatewaySettings(
        mcp_servers_path=write(tmp_path, "mcp_servers.yaml", TWO_SERVERS),
        policies_path=write(tmp_path, "policies.yaml", "default: allow\n"),
    )
    with pytest.raises(ConfigError, match="default: valor no permitido"):
        create_app(settings)


def test_repository_configuration_starts() -> None:
    """La configuración versionada (mcp_servers.yaml y policies.yaml) es coherente."""
    create_app(GatewaySettings())
