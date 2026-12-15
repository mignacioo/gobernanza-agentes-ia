"""Pruebas de seguridad (#42, historia #16): las acciones fuera de política se bloquean, no
llegan al servidor de destino y cada intento queda en la traza de auditoría (#47) como
``bloqueada``.

Las de este archivo usan servidores de ejemplo y corren en la CI. Las que usan la
configuración versionada y Odoo están al final, con la marca ``integration``.
"""

import json
from pathlib import Path

import pytest

from gateway.app import JUSTIFICATION, NEEDS_JUSTIFICATION, NO_AGENT, NOT_ALLOWED, UNKNOWN_AGENT
from gateway.audit import AuditEntry, AuditLog
from gateway.db import connect
from gateway_support import TWO_SERVERS, mcp_client, running_gateway, text

AGENT = "agente-comercial"


def audit_entries(tmp_path: Path) -> list[AuditEntry]:
    """Entradas de la traza que dejó el gateway de la prueba."""
    conn = connect(tmp_path / "gateway.db")
    try:
        return AuditLog(conn).entries()
    finally:
        conn.close()


POLICIES = """
default: deny
agents:
  agente-comercial:
    tools:
      uno.ping: {risk: bajo}
      uno.eco:
        risk: bajo
        deny_if: {field: texto, eq: "borrar todo"}
      dos.eco:
        risk: alto
        require_justification: true
"""

# (agente, herramienta, argumentos, mensaje al agente, motivo registrado)
BLOCKED = [
    pytest.param(
        AGENT,
        "uno.simular_caida",
        {JUSTIFICATION: "x"},
        NOT_ALLOWED,
        "uno.simular_caida no está permitida para agente-comercial",
        id="existe-sin-politica",
    ),
    pytest.param(
        AGENT,
        "uno.no_existe",
        {},
        NOT_ALLOWED,
        "uno.no_existe no está permitida para agente-comercial",
        id="inexistente",
    ),
    pytest.param(
        AGENT,
        "uno.eco",
        {"texto": "borrar todo"},
        NOT_ALLOWED,
        "uno.eco: texto bloqueado por deny_if",
        id="argumentos-vetados",
    ),
    pytest.param(
        AGENT,
        "dos.eco",
        {"texto": "hola"},
        NEEDS_JUSTIFICATION.format(tool="dos.eco"),
        "dos.eco exige una justificación",
        id="riesgo-alto-sin-justificacion",
    ),
    pytest.param(
        "agente-desconocido",
        "uno.ping",
        {},
        NOT_ALLOWED,
        "el agente agente-desconocido no tiene política",
        id="agente-sin-politica",
    ),
    pytest.param(
        None,
        "uno.ping",
        {},
        NO_AGENT,
        "invocación sin identificar al agente",
        id="sin-identificar",
    ),
]


@pytest.mark.parametrize(("agent", "tool", "arguments", "message", "reason"), BLOCKED)
async def test_blocked_action_is_rejected_and_logged(
    tmp_path: Path, agent: str | None, tool: str, arguments: dict, message: str, reason: str
) -> None:
    with running_gateway(tmp_path, TWO_SERVERS, POLICIES) as url:
        async with mcp_client(url, agent) as client:
            result = await client.call_tool(tool, arguments)
        # El servidor de destino sigue vivo: la acción bloqueada no llegó a ejecutarse
        # (uno.simular_caida termina el proceso si se ejecuta).
        async with mcp_client(url, AGENT) as client:
            alive = await client.call_tool("uno.ping", {})

    assert (result.is_error, text(result)) == (True, message)
    assert (alive.is_error, text(alive)) == (False, "pong")
    [entry, _] = audit_entries(tmp_path)
    assert entry.agent_id == (agent or UNKNOWN_AGENT)
    assert (entry.tool, entry.decision) == (tool, "bloqueada")
    assert entry.reason == reason


async def test_block_message_does_not_reveal_the_policy(tmp_path: Path) -> None:
    """Una herramienta que existe y una que no reciben la misma respuesta: el agente no puede
    sondear qué herramientas hay ni qué condición lo bloqueó."""
    with running_gateway(tmp_path, TWO_SERVERS, POLICIES) as url:
        async with mcp_client(url, AGENT) as client:
            answers = {
                text(await client.call_tool(tool, args))
                for tool, args in [
                    ("uno.simular_caida", {}),
                    ("uno.no_existe", {}),
                    ("uno.eco", {"texto": "borrar todo"}),
                ]
            }
    assert answers == {NOT_ALLOWED}


async def test_allowed_actions_are_logged_too(tmp_path: Path) -> None:
    """RS-AUD-01: también se registran las decisiones que no bloquean."""
    with running_gateway(tmp_path, TWO_SERVERS, POLICIES) as url:
        async with mcp_client(url, AGENT) as client:
            await client.call_tool("uno.eco", {"texto": "hola"})
            await client.call_tool("dos.eco", {"texto": "hola", JUSTIFICATION: "prueba"})
    entries = audit_entries(tmp_path)
    assert [(e.tool, e.decision, e.risk) for e in entries] == [
        ("uno.eco", "permitida", "bajo"),
        ("dos.eco", "pendiente", "alto"),
    ]
    # La justificación no se guarda en la traza (texto libre del agente): la de la solicitud
    # pendiente queda en la cola de aprobaciones, enlazada por approval_id.
    assert "prueba" not in json.dumps(
        [e.args_masked for e in entries] + [e.reason for e in entries]
    )
    assert entries[1].approval_id is not None
