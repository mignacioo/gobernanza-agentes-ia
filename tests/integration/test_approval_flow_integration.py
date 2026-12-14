"""Flujo de aprobación de punta a punta (#40, #86) con Odoo, el gateway y la configuración
versionada.

El agente comercial prepara un borrador (riesgo medio) y pide validarlo (riesgo alto): queda
una solicitud pendiente. Si el supervisor la aprueba por la API del gateway, la factura se
publica; si la rechaza, sigue en borrador; si la factura cambió mientras esperaba, no se
publica (GW-03). Requiere Odoo levantado (``-m integration``).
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
        data = json.loads(text(draft))
        invoice_id = data["factura_id"]
        pending = await client.call_tool(
            "facturacion.validar_factura",
            {
                "factura_id": invoice_id,
                "monto_total": data["monto_total"],
                "justificacion": "El cliente pidió la factura.",
            },
        )
    return {"factura_id": invoice_id, **json.loads(text(pending))}


async def request_status(url: str, approval_id: str) -> dict[str, Any]:
    async with mcp_client(url, AGENT) as client:
        result = await client.call_tool(
            "gobernanza.consultar_solicitud", {"solicitud_id": approval_id}
        )
    return json.loads(text(result))


def state_of(odoo: OdooClient, invoice_id: int) -> dict[str, Any]:
    return odoo.read("account.move", [invoice_id], ["state", "name", "amount_total"])[0]


async def approve(url: str, approval_id: str) -> httpx2.Response:
    async with httpx2.AsyncClient(base_url=url, timeout=60) as http:
        return await http.post(
            f"/api/approvals/{approval_id}/approve",
            json={"user": "supervisora", "comment": "Orden de compra recibida."},
        )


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

        response = await approve(url, pending["solicitud_id"])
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


async def test_changed_invoice_is_not_posted(
    tmp_path: Path, odoo: OdooClient, make_lead: Callable[..., int]
) -> None:
    """GW-03 (#86): si el borrador cambia en Odoo mientras espera la aprobación, aprobar no lo
    publica; la solicitud queda fallida y explica el motivo."""
    lead_id = make_lead(700_000)
    with running_gateway(tmp_path, CONFIG, POLICIES) as url:
        pending = await draft_and_request_validation(url, lead_id, 700_000)
        invoice_id = pending["factura_id"]
        # Alguien edita el borrador en Odoo antes de que el supervisor decida.
        [invoice] = odoo.read("account.move", [invoice_id], ["invoice_line_ids"])
        line_id = invoice["invoice_line_ids"][0]
        odoo.write(
            "account.move",
            [invoice_id],
            {"invoice_line_ids": [[1, line_id, {"price_unit": 900_000}]]},
        )
        response = await approve(url, pending["solicitud_id"])
        status = await request_status(url, pending["solicitud_id"])

    assert response.status_code == 200
    invoice = state_of(odoo, invoice_id)
    assert (invoice["state"], invoice["amount_total"]) == ("draft", 1_071_000)
    assert status["estado"] == "fallida"
    assert status["argumentos"]["monto_total"] == 833_000  # lo que vio el supervisor
    [message] = status["resultado"]["contenido"]
    assert "no coincide con el total actual" in message and "No se publicó" in message
