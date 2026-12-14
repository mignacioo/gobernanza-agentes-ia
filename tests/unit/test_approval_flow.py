"""Pruebas del flujo de aprobación del gateway (#40) con servidores de ejemplo, sin Odoo.

El riesgo alto crea una solicitud pendiente; al aprobarla se ejecuta la invocación original y,
al rechazarla, no se ejecuta nada. La prueba de punta a punta con Odoo está en
tests/integration/test_approval_flow_integration.py.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2
import pytest

from common.config import load_mcp_servers_config
from gateway.app import JUSTIFICATION, QUERY_REQUEST, Gateway
from gateway.approvals import ApprovalQueue, InvalidTransition
from gateway.db import connect
from gateway.downstream import Downstream
from gateway.policy import load_policies
from gateway_support import TWO_SERVERS, mcp_client, running_gateway, text, write

COMERCIAL = "agente-comercial"
OTRO = "agente-consulta"

# "uno.eco" con el texto "validar" es de riesgo alto: sirve de acción que requiere aprobación.
POLICIES = """
default: deny
agents:
  agente-comercial:
    tools:
      uno.eco:
        risk: bajo
        escalate_if: {field: texto, eq: "validar", to: alto}
  agente-consulta:
    tools:
      uno.ping: {risk: bajo}
"""

HIGH = {"texto": "validar", JUSTIFICATION: "El cliente lo pidió."}


@asynccontextmanager
async def open_gateway(tmp_path: Path) -> AsyncIterator[Gateway]:
    path = write(tmp_path, "mcp_servers.yaml", TWO_SERVERS)
    policy = load_policies(write(tmp_path, "policies.yaml", POLICIES))
    queue = ApprovalQueue(connect(tmp_path / "gateway.db"))
    async with Downstream(load_mcp_servers_config(path), path, timeout=10) as downstream:
        yield Gateway(downstream, policy, queue)


def count_calls(gateway: Gateway, monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Registra cada llamada al servidor downstream, sin impedirla."""
    calls: list[dict] = []
    original = gateway.downstream.call

    async def spy(route, arguments):
        calls.append(arguments)
        return await original(route, arguments)

    monkeypatch.setattr(gateway.downstream, "call", spy)
    return calls


async def request(gateway: Gateway) -> str:
    result = await gateway.handle_call(COMERCIAL, "uno.eco", dict(HIGH))
    return json.loads(text(result))["solicitud_id"]


async def query(gateway: Gateway, agent: str, approval_id: str):
    return await gateway.handle_call(agent, QUERY_REQUEST, {"solicitud_id": approval_id})


async def test_high_risk_creates_pending_request_without_executing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterio de #40: la acción queda pendiente hasta la decisión del supervisor."""
    async with open_gateway(tmp_path) as gateway:
        calls = count_calls(gateway, monkeypatch)
        approval_id = await request(gateway)
        status = json.loads(text(await query(gateway, COMERCIAL, approval_id)))
    assert calls == []
    assert status["estado"] == "pendiente"
    assert status["herramienta"] == "uno.eco"
    assert status["argumentos"] == {"texto": "validar"}  # sin la justificación
    assert status["justificacion"] == "El cliente lo pidió."
    assert status["riesgo"] == "alto"


async def test_approve_executes_original_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with open_gateway(tmp_path) as gateway:
        calls = count_calls(gateway, monkeypatch)
        approval_id = await request(gateway)
        approved = await gateway.approve(approval_id, "supervisora", "Revisado.")
        status = json.loads(text(await query(gateway, COMERCIAL, approval_id)))
    assert calls == [{"texto": "validar"}]
    assert approved.status == "ejecutada"
    assert approved.result == {"is_error": False, "contenido": ["validar"]}
    assert (status["estado"], status["decidida_por"]) == ("ejecutada", "supervisora")
    assert status["resultado"]["contenido"] == ["validar"]


async def test_reject_does_not_execute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Criterio de #40: si se rechaza, no se ejecuta nada; el agente ve el motivo."""
    async with open_gateway(tmp_path) as gateway:
        calls = count_calls(gateway, monkeypatch)
        approval_id = await request(gateway)
        rejected = await gateway.reject(approval_id, "supervisora", "Falta la orden de compra.")
        status = json.loads(text(await query(gateway, COMERCIAL, approval_id)))
    assert calls == []
    assert rejected.status == "rechazada"
    assert (status["estado"], status["comentario"]) == ("rechazada", "Falta la orden de compra.")


async def test_second_approval_does_not_execute_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seguridad de #15: una acción resuelta no se ejecuta dos veces."""
    async with open_gateway(tmp_path) as gateway:
        calls = count_calls(gateway, monkeypatch)
        approval_id = await request(gateway)
        await gateway.approve(approval_id, "supervisora", None)
        with pytest.raises(InvalidTransition):
            await gateway.approve(approval_id, "otro supervisor", None)
    assert len(calls) == 1


async def test_failed_execution_is_recorded(tmp_path: Path) -> None:
    """Si el servidor ya no publica la herramienta al aprobar, la solicitud queda fallida."""
    async with open_gateway(tmp_path) as gateway:
        approval_id = await request(gateway)
        del gateway.downstream.routes["uno.eco"]
        failed = await gateway.approve(approval_id, "supervisora", None)
    assert failed.status == "fallida"
    assert failed.result == {
        "is_error": True,
        "contenido": ["La herramienta uno.eco no está disponible."],
    }


async def test_agent_only_sees_its_own_requests(tmp_path: Path) -> None:
    async with open_gateway(tmp_path) as gateway:
        approval_id = await request(gateway)
        other = await query(gateway, OTRO, approval_id)
        unknown = await query(gateway, COMERCIAL, "no-existe")
    assert other.is_error and text(other) == f"No existe una solicitud con id {approval_id}."
    assert unknown.is_error and text(unknown) == "No existe una solicitud con id no-existe."


# --- API HTTP de aprobaciones ----------------------------------------------------------


async def test_http_api_approves_and_rejects(tmp_path: Path) -> None:
    with running_gateway(tmp_path, TWO_SERVERS, POLICIES) as url:
        async with mcp_client(url, COMERCIAL) as client:
            first = json.loads(text(await client.call_tool("uno.eco", dict(HIGH))))
            second = json.loads(text(await client.call_tool("uno.eco", dict(HIGH))))
        async with httpx2.AsyncClient(base_url=url) as http:
            approve = f"/api/approvals/{first['solicitud_id']}/approve"
            ok = await http.post(approve, json={"user": "supervisora", "comment": "Revisado."})
            again = await http.post(approve, json={"user": "supervisora"})
            rejected = await http.post(
                f"/api/approvals/{second['solicitud_id']}/reject",
                json={"user": "supervisora", "comment": "No corresponde."},
            )
            missing = await http.post("/api/approvals/no-existe/approve", json={"user": "x"})
            no_user = await http.post(approve, json={"user": ""})

    assert ok.status_code == 200
    assert ok.json()["estado"] == "ejecutada"
    assert ok.json()["resultado"]["contenido"] == ["validar"]
    assert again.status_code == 409
    assert "está ejecutada; no se puede aprobar" in again.json()["detail"]
    assert (rejected.status_code, rejected.json()["estado"]) == (200, "rechazada")
    assert missing.status_code == 404
    assert no_user.status_code == 422
