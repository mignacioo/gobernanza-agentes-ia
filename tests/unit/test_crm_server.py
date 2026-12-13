"""Pruebas unitarias del servidor MCP de CRM (#35) con un Odoo falso: corren en la CI.

Las pruebas contra el Odoo real están en tests/integration/test_crm_server_integration.py.
"""

import json
from typing import Any

import pytest
from mcp import Client

from mcp_servers.common import build_server
from mcp_servers.crm.server import create_tools


class FakeOdoo:
    """Imita OdooClient: responde según el modelo y guarda los dominios recibidos."""

    def __init__(self, records: dict[str, list[dict[str, Any]]]) -> None:
        self.records = records
        self.calls: list[tuple[str, Any]] = []

    def search_read(self, model, domain=None, fields=None, limit=None):
        self.calls.append((model, domain))
        rows = self.records.get(model, [])
        if model == "res.partner" and domain and domain[0][0] == "id":
            rows = [row for row in rows if row["id"] == domain[0][2] and row.get("is_company")]
        return rows[:limit] if limit else rows

    def read(self, model, ids, fields=None):
        self.calls.append((model, ids))
        return [row for row in self.records.get(f"{model}:contactos", []) if row["id"] in ids]


EMPRESA = {
    "id": 12,
    "is_company": True,
    "name": "Comercial Rojas Ltda.",
    "vat": "77607893-K",
    "email": "contacto@example.com",
    "phone": "+56 2 2345 6789",
    "city": "Temuco",
    "street": "Av. Alemania 123",
    "comment": "<p>Cliente desde 2020.</p><p>Paga a 30 &amp; 60 días.</p>",
    "child_ids": [40],
}
CONTACTO = {
    "id": 40,
    "name": "Ana Pérez",
    "function": "Compras",
    "email": "ana@example.com",
    "phone": False,
}
OPORTUNIDAD = {
    "id": 44,
    "name": "Migración de datos",
    "stage_id": [3, "Proposition"],
    "expected_revenue": 8_650_000.0,
    "probability": 40.0,
}


def fake_odoo() -> FakeOdoo:
    return FakeOdoo(
        {
            "res.partner": [EMPRESA],
            "res.partner:contactos": [CONTACTO],
            "crm.lead": [OPORTUNIDAD],
        }
    )


async def call(odoo: FakeOdoo, tool: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
    """Invoca la herramienta por MCP, como lo hará el gateway."""
    server = build_server("crm", create_tools(odoo), "config/mcp_servers.yaml")
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    text = result.content[0].text
    return result.is_error, (text if result.is_error else json.loads(text))


async def test_tools_have_spanish_descriptions_and_schemas() -> None:
    server = build_server("crm", create_tools(fake_odoo()), "config/mcp_servers.yaml")
    async with Client(server) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert sorted(tools) == ["buscar_clientes", "listar_oportunidades", "obtener_cliente"]
    assert tools["buscar_clientes"].description.startswith("Busca empresas cliente")
    texto = tools["buscar_clientes"].input_schema["properties"]["texto"]
    assert texto["description"] == "Nombre, parte del nombre o RUT de la empresa cliente."
    etapa = tools["listar_oportunidades"].input_schema["properties"]["etapa"]
    assert "ganada" in json.dumps(etapa)


async def test_buscar_clientes_searches_companies_by_name_or_rut() -> None:
    odoo = fake_odoo()
    is_error, data = await call(odoo, "buscar_clientes", {"texto": "77.607.893-K", "limite": 5})
    assert not is_error
    assert data["clientes"] == [
        {
            "id": 12,
            "nombre": "Comercial Rojas Ltda.",
            "rut": "77607893-K",
            "correo": "contacto@example.com",
            "telefono": "+56 2 2345 6789",
            "ciudad": "Temuco",
        }
    ]
    assert data["odoo_refs"] == ["res.partner:12"]
    # Solo empresas; el RUT se busca sin puntos, como lo guarda Odoo.
    model, domain = odoo.calls[0]
    assert model == "res.partner"
    assert domain == [
        ["is_company", "=", True],
        "|",
        ["name", "ilike", "77.607.893-K"],
        ["vat", "ilike", "77607893-K"],
    ]


async def test_obtener_cliente_returns_detail_notes_as_text_and_contacts() -> None:
    is_error, data = await call(fake_odoo(), "obtener_cliente", {"cliente_id": 12})
    assert not is_error
    cliente = data["cliente"]
    assert cliente["direccion"] == "Av. Alemania 123"
    assert cliente["notas"] == "Cliente desde 2020.\nPaga a 30 & 60 días."
    assert cliente["contactos"] == [
        {
            "id": 40,
            "nombre": "Ana Pérez",
            "cargo": "Compras",
            "correo": "ana@example.com",
            "telefono": None,
        }
    ]
    assert data["odoo_refs"] == ["res.partner:12", "res.partner:40"]


async def test_listar_oportunidades_translates_stage_and_filters() -> None:
    odoo = fake_odoo()
    is_error, data = await call(
        odoo, "listar_oportunidades", {"cliente_id": 12, "etapa": "propuesta"}
    )
    assert not is_error
    assert data["oportunidades"] == [
        {
            "id": 44,
            "nombre": "Migración de datos",
            "etapa": "propuesta",
            "monto_esperado": 8_650_000.0,
            "probabilidad": 40.0,
        }
    ]
    assert data["odoo_refs"] == ["res.partner:12", "crm.lead:44"]
    assert odoo.calls[-1] == (
        "crm.lead",
        [
            ["partner_id", "=", 12],
            ["type", "=", "opportunity"],
            ["stage_id.name", "=", "Proposition"],
        ],
    )


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        ("obtener_cliente", {"cliente_id": 999}, "No existe un cliente con id 999."),
        ("listar_oportunidades", {"cliente_id": 999}, "No existe un cliente con id 999."),
        ("buscar_clientes", {"texto": "a"}, "at least 2 characters"),
        ("listar_oportunidades", {"cliente_id": 12, "etapa": "perdida"}, "etapa"),
    ],
)
async def test_errors_are_readable(tool: str, arguments: dict, expected: str) -> None:
    is_error, text = await call(fake_odoo(), tool, arguments)
    assert is_error
    assert expected in text
