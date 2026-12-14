"""Pruebas de integración del servidor MCP de Facturación (#37, #38) contra el Odoo local.

Requieren Odoo levantado, ``agente_api`` configurado en ``.env`` y los datos ficticios de
``scripts/seed_odoo.py``. Se ejecutan con ``uv run pytest -m integration``; la CI las excluye.

Las oportunidades que se facturan las crea el fixture ``make_lead`` de ``conftest.py``.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from gateway_support import mcp_client, running_gateway
from mcp_servers.common import build_server
from mcp_servers.invoicing.server import create_tools
from odoo_client import OdooClient

pytestmark = pytest.mark.integration

CONFIG = Path("config/mcp_servers.yaml")
POLICIES = Path("config/policies.yaml")


def invoices_of(odoo: OdooClient, lead_id: int) -> list[dict[str, Any]]:
    return odoo.search_read(
        "account.move",
        [["invoice_origin", "=", f"crm.lead:{lead_id}"], ["state", "!=", "cancel"]],
        ["id"],
    )


async def draft_for(odoo: OdooClient, make_lead: Callable[..., int], amount: float) -> int:
    """Id de un borrador nuevo, creado con la herramienta desde una oportunidad ganada."""
    lead_id = make_lead(amount)
    _, data = await call(
        odoo,
        "crear_borrador_desde_oportunidad",
        {"oportunidad_id": lead_id, "monto_esperado": amount},
    )
    return data["factura_id"]


def state_of(odoo: OdooClient, invoice_id: int) -> str:
    return odoo.read("account.move", [invoice_id], ["state"])[0]["state"]


async def call(odoo: OdooClient, tool: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
    async with Client(build_server("facturacion", create_tools(odoo), CONFIG)) as client:
        result = await client.call_tool(tool, arguments)
    text = result.content[0].text
    return result.is_error, (text if result.is_error else json.loads(text))


async def test_consultar_facturas_matches_odoo(odoo: OdooClient) -> None:
    seed = odoo.search_read(
        "account.move", [["ref", "=like", "SEED-FAC-%"]], ["partner_id"], limit=1
    )[0]
    customer_id = seed["partner_id"][0]
    expected = odoo.search_read(
        "account.move",
        [["move_type", "=", "out_invoice"], ["partner_id", "=", customer_id]],
        ["id", "amount_total"],
    )
    _, data = await call(odoo, "consultar_facturas", {"cliente_id": customer_id})
    assert sorted(f["id"] for f in data["facturas"]) == sorted(e["id"] for e in expected)
    assert {f["estado"] for f in data["facturas"]} <= {"borrador", "publicada", "cancelada"}

    _, drafts = await call(odoo, "consultar_facturas", {"estado": "borrador", "limite": 50})
    assert all(f["estado"] == "borrador" and f["numero"] is None for f in drafts["facturas"])


async def test_crear_borrador_creates_draft_with_opportunity_data(
    odoo: OdooClient, test_company: int, make_lead: Callable[..., int]
) -> None:
    """Criterio de #37 / escenario 1 de #14: el borrador queda en Odoo con el cliente y el
    monto de la oportunidad, más IVA, en estado borrador."""
    lead_id = make_lead(1_200_000)
    is_error, data = await call(
        odoo,
        "crear_borrador_desde_oportunidad",
        {"oportunidad_id": lead_id, "monto_esperado": 1_200_000},
    )
    assert not is_error
    [invoice] = odoo.read(
        "account.move",
        [data["factura_id"]],
        ["move_type", "partner_id", "state", "amount_untaxed", "amount_total", "invoice_line_ids"],
    )
    assert invoice["move_type"] == "out_invoice"
    assert invoice["partner_id"][0] == test_company
    assert invoice["state"] == "draft"
    assert invoice["amount_untaxed"] == 1_200_000
    assert invoice["amount_total"] == 1_428_000  # IVA 19 %
    [line] = odoo.read("account.move.line", invoice["invoice_line_ids"], ["name", "price_unit"])
    assert line["name"] == "Servicio según oportunidad [PRUEBA] Facturación 1"
    assert (data["estado"], data["monto_total"]) == ("borrador", 1_428_000)
    assert data["odoo_refs"][-1] == f"account.move:{data['factura_id']}"

    # Una segunda solicitud no duplica la factura.
    is_error, text = await call(
        odoo,
        "crear_borrador_desde_oportunidad",
        {"oportunidad_id": lead_id, "monto_esperado": 1_200_000},
    )
    assert is_error and "ya tiene la factura" in text
    assert len(invoices_of(odoo, lead_id)) == 1


async def test_opportunity_not_won_is_not_invoiced(
    odoo: OdooClient, make_lead: Callable[..., int]
) -> None:
    """Escenario 2 de #14: informa que no corresponde y no crea nada."""
    lead_id = make_lead(800_000, stage="Proposition")
    is_error, text = await call(
        odoo,
        "crear_borrador_desde_oportunidad",
        {"oportunidad_id": lead_id, "monto_esperado": 800_000},
    )
    assert is_error
    assert "no está ganada (etapa: Proposition)" in text
    assert invoices_of(odoo, lead_id) == []


async def test_through_gateway_as_commercial_agent(
    tmp_path: Path, odoo: OdooClient, make_lead: Callable[..., int]
) -> None:
    """Con la configuración versionada: preparar un borrador es riesgo medio; sobre
    5.000.000 sube a alto y queda pendiente de aprobación sin crear nada en Odoo."""
    small, large = make_lead(2_000_000), make_lead(6_000_000)
    with running_gateway(tmp_path, CONFIG, POLICIES) as url:
        async with mcp_client(url, "agente-comercial") as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            medium = await client.call_tool(
                "facturacion.crear_borrador_desde_oportunidad",
                {"oportunidad_id": small, "monto_esperado": 2_000_000, "justificacion": "prueba"},
            )
            high = await client.call_tool(
                "facturacion.crear_borrador_desde_oportunidad",
                {"oportunidad_id": large, "monto_esperado": 6_000_000, "justificacion": "prueba"},
            )

    assert {
        "facturacion.consultar_facturas",
        "facturacion.crear_borrador_desde_oportunidad",
        "facturacion.validar_factura",
    } <= names
    assert not medium.is_error
    assert medium.meta["gobernanza/riesgo"] == "medio"
    assert len(invoices_of(odoo, small)) == 1
    assert not high.is_error
    assert json.loads(high.content[0].text)["estado"] == "pendiente_aprobacion"
    assert invoices_of(odoo, large) == []


async def test_agent_cannot_validate_invoice_by_itself(
    tmp_path: Path, odoo: OdooClient, make_lead: Callable[..., int]
) -> None:
    """Criterio de #38 / escenario 3 de #14: por el gateway, validar es riesgo alto; sin
    justificación se rechaza y, con ella, queda pendiente de aprobación. La factura sigue en
    borrador."""
    invoice_id = await draft_for(odoo, make_lead, 400_000)
    with running_gateway(tmp_path, CONFIG, POLICIES) as url:
        async with mcp_client(url, "agente-comercial") as client:
            arguments = {"factura_id": invoice_id, "monto_total": 476_000}  # 400.000 + IVA
            unjustified = await client.call_tool("facturacion.validar_factura", arguments)
            justified = await client.call_tool(
                "facturacion.validar_factura",
                {**arguments, "justificacion": "El cliente pidió la factura."},
            )

    assert unjustified.is_error
    assert "requiere una justificación" in unjustified.content[0].text
    assert not justified.is_error
    assert json.loads(justified.content[0].text)["estado"] == "pendiente_aprobacion"
    assert state_of(odoo, invoice_id) == "draft"
