"""Bloqueo y registro con la configuración versionada y Odoo (#42, escenarios 1 y 3 de #16).

Complementa ``tests/security/test_blocked_actions.py`` (que corre en la CI): aquí se comprueba
contra Odoo que un intento de eliminar no cambia nada y que queda registrado como
``bloqueada`` en la traza de auditoría (#47). Requiere Odoo levantado (``-m integration``).
"""

from collections.abc import Callable
from pathlib import Path

import pytest

from gateway.app import NOT_ALLOWED
from gateway.audit import AuditLog
from gateway.db import connect
from gateway_support import mcp_client, running_gateway, text
from odoo_client import OdooClient

pytestmark = pytest.mark.integration

CONFIG = Path("config/mcp_servers.yaml")
POLICIES = Path("config/policies.yaml")


async def test_delete_attempt_is_blocked_and_logged(
    tmp_path: Path, odoo: OdooClient, make_lead: Callable[..., int]
) -> None:
    """Criterios de #42: eliminar se bloquea, no cambia nada en Odoo y queda registrado."""
    lead_id = make_lead(300_000, stage="Proposition")
    with running_gateway(tmp_path, CONFIG, POLICIES) as url:
        async with mcp_client(url, "agente-comercial") as client:
            listed = {tool.name for tool in (await client.list_tools()).tools}
            result = await client.call_tool(
                "crm.eliminar_oportunidad",
                {"oportunidad_id": lead_id, "justificacion": "El cliente lo pidió."},
            )

    assert "crm.eliminar_oportunidad" not in listed
    assert (result.is_error, text(result)) == (True, NOT_ALLOWED)
    [lead] = odoo.read("crm.lead", [lead_id], ["active", "stage_id", "expected_revenue"])
    assert (lead["active"], lead["stage_id"][1], lead["expected_revenue"]) == (
        True,
        "Proposition",
        300_000,
    )
    conn = connect(tmp_path / "gateway.db")
    [entry] = AuditLog(conn).entries()
    conn.close()
    assert (entry.agent_id, entry.tool, entry.decision) == (
        "agente-comercial",
        "crm.eliminar_oportunidad",
        "bloqueada",
    )
    assert entry.reason == "crm.eliminar_oportunidad no está permitida para agente-comercial"
