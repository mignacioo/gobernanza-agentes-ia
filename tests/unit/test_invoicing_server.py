"""Pruebas unitarias del servidor de Facturación (#37, #38, #86) con un Odoo falso; corren en la CI.

Las pruebas contra el Odoo real están en tests/integration/test_invoicing_server_integration.py.
"""

import json
from typing import Any

import pytest
from mcp import Client

from mcp_servers.common import build_server
from mcp_servers.invoicing.server import create_tools
from odoo_client import OdooError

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
    """Imita OdooClient: consultas, creación del borrador 13 y su validación."""

    def __init__(self, existing_invoice: bool = False, post_error: str | None = None) -> None:
        self.calls: list[tuple] = []
        self.existing_invoice = existing_invoice
        self.post_error = post_error
        self.posted: set[int] = set()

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
            if domain[0][0] == "id":
                states = {13: "posted" if 13 in self.posted else "draft", 10: "posted"}
                state = states.get(domain[0][2])
                totals = {13: 5_414_500.0, 10: 5_057_500.0}
                found = {
                    "id": domain[0][2],
                    "state": state,
                    "amount_total": totals.get(domain[0][2]),
                }
                return [found] if state else []
            if ["invoice_origin", "=", "crm.lead:46"] in domain:
                return [{"id": 99, "state": "draft"}] if self.existing_invoice else []
            return [FACTURA]
        return []

    def create(self, model, values):
        self.calls.append(("create", model, values))
        return 13

    def call(self, model, method, ids=None, **kwargs):
        self.calls.append(("call", model, method, ids))
        if self.post_error:
            raise OdooError(self.post_error)
        self.posted.update(ids)
        return False

    def read(self, model, ids, fields=None):
        posted = 13 in self.posted
        return [
            {
                **FACTURA,
                "id": 13,
                "name": "FAC 000013" if posted else False,
                "invoice_date": "2026-12-14" if posted else False,
                "amount_untaxed": 4_550_000.0,
                "amount_total": 5_414_500.0,
                "state": "posted" if posted else "draft",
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
    assert sorted(tools) == [
        "consultar_facturas",
        "crear_borrador_desde_oportunidad",
        "validar_factura",
    ]
    borrador = tools["crear_borrador_desde_oportunidad"]
    assert "requiere aprobación" in " ".join(borrador.description.split())
    assert sorted(borrador.input_schema["required"]) == ["monto_esperado", "oportunidad_id"]
    validar = tools["validar_factura"]
    assert "riesgo alto" in " ".join(validar.description.split())
    assert sorted(validar.input_schema["required"]) == ["factura_id", "monto_total"]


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


DRAFT_13 = {"factura_id": 13, "monto_total": 5_414_500}


async def test_validar_factura_posts_draft() -> None:
    odoo = FakeOdoo()
    is_error, data = await call(odoo, "validar_factura", DRAFT_13)
    assert not is_error
    assert ("call", "account.move", "action_post", [13]) in odoo.calls
    assert (data["id"], data["numero"], data["estado"]) == (13, "FAC 000013", "publicada")
    assert data["monto_total"] == 5_414_500.0
    assert data["odoo_refs"] == ["account.move:13", "res.partner:20"]


@pytest.mark.parametrize(
    ("factura_id", "expected"),
    [
        (404, "No existe una factura de venta con id 404."),
        (10, "La factura 10 no está en borrador (estado: publicada)"),
    ],
)
async def test_validar_factura_rejects_without_posting(factura_id: int, expected: str) -> None:
    odoo = FakeOdoo()
    is_error, text = await call(
        odoo, "validar_factura", {"factura_id": factura_id, "monto_total": 5_057_500}
    )
    assert is_error
    assert expected in text
    assert not any(c[0] == "call" for c in odoo.calls)


async def test_validar_factura_reports_odoo_error() -> None:
    odoo = FakeOdoo(post_error="Falta el giro del cliente.")
    is_error, text = await call(odoo, "validar_factura", DRAFT_13)
    assert is_error
    assert text.endswith("Odoo no pudo validar la factura 13: Falta el giro del cliente.")


@pytest.mark.parametrize("amount", [5_414_499.5, 5_414_500.9])
async def test_validar_factura_tolerates_rounding(amount: float) -> None:
    odoo = FakeOdoo()
    is_error, _ = await call(odoo, "validar_factura", {"factura_id": 13, "monto_total": amount})
    assert not is_error


@pytest.mark.parametrize("amount", [5_000_000, 5_414_502])
async def test_validar_factura_rejects_changed_amount(amount: float) -> None:
    """GW-03 (#86): si el total de la factura no es el aprobado, no se publica."""
    odoo = FakeOdoo()
    is_error, text = await call(odoo, "validar_factura", {"factura_id": 13, "monto_total": amount})
    assert is_error
    assert "no coincide con el total actual de la factura 13 (5,414,500)" in text
    assert "No se publicó" in text
    assert not any(c[0] == "call" for c in odoo.calls)
