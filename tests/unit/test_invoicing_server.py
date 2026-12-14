"""Pruebas unitarias del servidor MCP de Facturación (#37) con un Odoo falso: corren en la CI.

Las pruebas contra el Odoo real están en tests/integration/test_invoicing_server_integration.py.
"""

import json
from typing import Any

import pytest
from mcp import Client

from mcp_servers.common import build_server
from mcp_servers.invoicing.server import create_tools

GANADA = {
    "id": 46,
    "name": "Consultoría de procesos · Comercial Farías",
    "partner_id": [20, "Comercial Farías"],
    "expected_revenue": 4_550_000.0,
    "stage_id": [4, "Won"],
}
PROPUESTA = {**GANADA, "id": 11, "stage_id": [3, "Proposition"]}
FACTURA = {
    "id": 10,
    "name": "FAC 000010",
    "partner_id": [20, "Comercial Farías"],
    "invoice_date": "2026-11-02",
    "amount_untaxed": 4_250_000.0,
    "amount_total": 5_057_500.0,
    "state": "posted",
    "payment_state": "not_paid",
    "invoice_origin": False,
}


class FakeOdoo:
    """Imita OdooClient para las consultas y la creación del borrador."""

    def __init__(self, existing_invoice: bool = False) -> None:
        self.calls: list[tuple] = []
        self.existing_invoice = existing_invoice

    def search_read(self, model, domain=None, fields=None, limit=None):
        self.calls.append(("search_read", model, domain))
        if model == "crm.lead":
            lead = {46: GANADA, 11: PROPUESTA}.get(domain[0][2])
            if lead is None:
                return []
            if ["stage_id.is_won", "=", True] in domain:
                return [lead] if lead["stage_id"][1] == "Won" else []
            return [lead]
        if model == "account.tax":
            return [{"id": 7}]
        if model == "account.move":
            if ["invoice_origin", "=", "crm.lead:46"] in domain:
                return [{"id": 99, "state": "draft"}] if self.existing_invoice else []
            return [FACTURA]
        return []

    def create(self, model, values):
        self.calls.append(("create", model, values))
        return 13

    def read(self, model, ids, fields=None):
        return [
            {
                **FACTURA,
                "id": 13,
                "name": False,
                "amount_untaxed": 4_550_000.0,
                "amount_total": 5_414_500.0,
                "state": "draft",
            }
        ]


async def call(odoo: FakeOdoo, tool: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
    server = build_server("facturacion", create_tools(odoo), "config/mcp_servers.yaml")
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    text = result.content[0].text
    return result.is_error, (text if result.is_error else json.loads(text))


async def test_tools_have_spanish_descriptions_and_schemas() -> None:
    server = build_server("facturacion", create_tools(FakeOdoo()), "config/mcp_servers.yaml")
    async with Client(server) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert sorted(tools) == ["consultar_facturas", "crear_borrador_desde_oportunidad"]
    borrador = tools["crear_borrador_desde_oportunidad"]
    assert "requiere aprobación" in " ".join(borrador.description.split())
    assert sorted(borrador.input_schema["required"]) == ["monto_esperado", "oportunidad_id"]


async def test_consultar_facturas_filters_and_translates() -> None:
    odoo = FakeOdoo()
    is_error, data = await call(
        odoo, "consultar_facturas", {"cliente_id": 20, "estado": "publicada"}
    )
    assert not is_error
    assert data["facturas"] == [
        {
            "id": 10,
            "numero": "FAC 000010",
            "cliente_id": 20,
            "cliente": "Comercial Farías",
            "fecha": "2026-11-02",
            "monto_neto": 4_250_000.0,
            "monto_total": 5_057_500.0,
            "estado": "publicada",
            "estado_pago": "no_pagada",
        }
    ]
    assert data["odoo_refs"] == ["account.move:10"]
    assert odoo.calls[0][2] == [
        ["move_type", "=", "out_invoice"],
        ["partner_id", "=", 20],
        ["state", "=", "posted"],
    ]


async def test_crear_borrador_from_won_opportunity() -> None:
    odoo = FakeOdoo()
    arguments = {"oportunidad_id": 46, "monto_esperado": 4_550_000}
    is_error, data = await call(odoo, "crear_borrador_desde_oportunidad", arguments)
    assert not is_error
    assert data == {
        "factura_id": 13,
        "cliente": "Comercial Farías",
        "monto_neto": 4_550_000.0,
        "monto_total": 5_414_500.0,
        "estado": "borrador",
        "odoo_refs": ["crm.lead:46", "res.partner:20", "account.move:13"],
    }
    [create] = [c for c in odoo.calls if c[0] == "create"]
    assert create[2] == {
        "move_type": "out_invoice",
        "partner_id": 20,
        "invoice_origin": "crm.lead:46",
        "invoice_line_ids": [
            [
                0,
                0,
                {
                    "name": "Servicio según oportunidad Consultoría de procesos · Comercial Farías",
                    "quantity": 1,
                    "price_unit": 4_550_000.0,
                    "tax_ids": [[6, 0, [7]]],
                },
            ]
        ],
    }


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (
            {"oportunidad_id": 11, "monto_esperado": 4_550_000},
            "no está ganada (etapa: Proposition)",
        ),
        ({"oportunidad_id": 999, "monto_esperado": 1}, "No existe una oportunidad con id 999."),
        ({"oportunidad_id": 46, "monto_esperado": 1_000}, "no coincide con el de la oportunidad"),
        ({"oportunidad_id": 46, "monto_esperado": 0}, "greater than 0"),
        ({"oportunidad_id": 46}, "monto_esperado"),
    ],
)
async def test_crear_borrador_rejects_without_creating(arguments: dict, expected: str) -> None:
    """Escenario 2 de #14 y validaciones: error explicativo y nada creado en Odoo."""
    odoo = FakeOdoo()
    is_error, text = await call(odoo, "crear_borrador_desde_oportunidad", arguments)
    assert is_error
    assert expected in text
    assert not any(c[0] == "create" for c in odoo.calls)


async def test_crear_borrador_does_not_duplicate_invoices() -> None:
    odoo = FakeOdoo(existing_invoice=True)
    is_error, text = await call(
        odoo,
        "crear_borrador_desde_oportunidad",
        {"oportunidad_id": 46, "monto_esperado": 4_550_000},
    )
    assert is_error
    assert "ya tiene la factura id 99 (borrador)" in text
    assert not any(c[0] == "create" for c in odoo.calls)
