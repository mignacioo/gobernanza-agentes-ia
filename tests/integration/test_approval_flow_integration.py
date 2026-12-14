"""Flujo de aprobación de punta a punta (#40) con Odoo, el gateway y la configuración versionada.

El agente comercial prepara un borrador (riesgo medio) y pide validarlo (riesgo alto): queda
una solicitud pendiente. Si el supervisor la aprueba por la API del gateway, la factura se
publica; si la rechaza, sigue en borrador. Requiere Odoo levantado (``-m integration``).
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest

from gateway_support import mcp_client, running_gateway, text
from odoo_client import OdooClient

pytestmark = pytest.mark.integration

CONFIG = Path("config/mcp_servers.yaml")
POLICIES = Path("config/policies.yaml")
AGENT = "agente-comercial"


async def draft_and_request_validation(url: str, lead_id: int, amount: float) -> dict[str, Any]:
    """Como el agente: crea el borrador y pide validarlo. Devuelve la respuesta pendiente."""
    async with mcp_client(url, AGENT) as client:
        draft = await client.call_tool(
            "facturacion.crear_borrador_desde_oportunidad",
            {"oportunidad_id": lead_id, "monto_esperado": amount, "justificacion": "prueba"},
        )
        invoice_id = json.loads(text(draft))["factura_id"]
        pending = await client.call_tool(
            "facturacion.validar_factura",
            {"factura_id": invoice_id, "justificacion": "El cliente pidió la factura."},
        )
    return {"factura_id": invoice_id, **json.loads(text(pending))}


async def request_status(url: str, approval_id: str) -> dict[str, Any]:
    async with mcp_client(url, AGENT) as client:
        result = await client.call_tool(
            "gobernanza.consultar_solicitud", {"solicitud_id": approval_id}
        )
    return json.loads(text(result))


def state_of(odoo: OdooClient, invoice_id: int) -> dict[str, Any]:
    return odoo.read("account.move", [invoice_id], ["state", "name"])[0]


async def test_approved_validation_posts_invoice(
    tmp_path: Path, odoo: OdooClient, make_lead: Callable[..., int]
) -> None:
    """Borrador → solicitud de validación → aprobar → factura publicada."""
    lead_id = make_lead(500_000)
    with running_gateway(tmp_path, CONFIG, POLICIES) as url:
        pending = await draft_and_request_validation(url, lead_id, 500_000)
        invoice_id = pending["factura_id"]
        assert pending["estado"] == "pendiente_aprobacion"
        assert state_of(odoo, invoice_id)["state"] == "draft"  # pendiente: aún no se ejecuta

        async with httpx2.AsyncClient(base_url=url, timeout=60) as http:
            response = await http.post(
                f"/api/approvals/{pending['solicitud_id']}/approve",
                json={"user": "supervisora", "comment": "Orden de compra recibida."},
            )
        status = await request_status(url, pending["solicitud_id"])

    assert response.status_code == 200
    invoice = state_of(odoo, invoice_id)
    assert invoice["state"] == "posted" and invoice["name"]
    assert status["estado"] == "ejecutada"
    assert status["decidida_por"] == "supervisora"
    [result] = status["resultado"]["contenido"]
    assert json.loads(result)["numero"] == invoice["name"]


async def test_rejected_validation_keeps_draft(
    tmp_path: Path, odoo: OdooClient, make_lead: Callable[..., int]
) -> None:
    """Criterio de #40 y escenario 2 de #15: si se rechaza, la factura sigue en borrador y el
    agente puede informar el motivo."""
    lead_id = make_lead(600_000)
    with running_gateway(tmp_path, CONFIG, POLICIES) as url:
        pending = await draft_and_request_validation(url, lead_id, 600_000)
        async with httpx2.AsyncClient(base_url=url, timeout=60) as http:
            response = await http.post(
                f"/api/approvals/{pending['solicitud_id']}/reject",
                json={"user": "supervisora", "comment": "Falta la orden de compra."},
            )
        status = await request_status(url, pending["solicitud_id"])

    assert response.status_code == 200
    assert state_of(odoo, pending["factura_id"])["state"] == "draft"
    assert (status["estado"], status["comentario"]) == ("rechazada", "Falta la orden de compra.")
