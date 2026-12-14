"""Pruebas unitarias del servidor MCP de CRM (#35, #36) con un Odoo falso: corren en la CI.

Las pruebas contra el Odoo real están en tests/integration/test_crm_server_integration.py.
"""

import json
from typing import Any

import pytest
from mcp import Client

from mcp_servers.common import build_server
from mcp_servers.crm.server import create_tools
from odoo_client import OdooPermissionError


class FakeOdoo:
    """Imita OdooClient: responde según el modelo y guarda los dominios recibidos."""

    def __init__(self, records: dict[str, list[dict[str, Any]]]) -> None:
        self.records = records
        self.calls: list[tuple[str, Any]] = []

    def search_read(self, model, domain=None, fields=None, limit=None):
        self.calls.append((model, domain))
        rows = self.records.get(model, [])
        if model in ("res.partner", "crm.lead") and domain and domain[0][0] == "id":
            rows = [row for row in rows if row["id"] == domain[0][2]]
            if model == "res.partner":
                rows = [row for row in rows if row.get("is_company")]
        return rows[:limit] if limit else rows

    def read(self, model, ids, fields=None):
        self.calls.append((model, ids))
        return [row for row in self.records.get(f"{model}:contactos", []) if row["id"] in ids]

    def create(self, model, values):
        self.calls.append(("create", model, values))
        stage = next(s for s in STAGES if s["id"] == values["stage_id"])
        lead = {
            "id": 50,
            "name": values["name"],
            "stage_id": [stage["id"], stage["name"]],
            "expected_revenue": values["expected_revenue"],
            "probability": 10.0,
        }
        self.records["crm.lead"].append(lead)
        return 50

    def write(self, model, ids, values):
        self.calls.append(("write", model, ids, values))
        for lead in self.records[model]:
            if lead["id"] in ids:
                if "stage_id" in values:
                    stage = next(s for s in STAGES if s["id"] == values["stage_id"])
                    lead["stage_id"] = [stage["id"], stage["name"]]
                if "expected_revenue" in values:
                    lead["expected_revenue"] = values["expected_revenue"]
        return True

    def call(self, model, method, ids=None, **kwargs):
        self.calls.append(("call", model, method, ids, kwargs))
        if method == "unlink":
            raise OdooPermissionError("Acceso denegado", status_code=403)
        return [700]  # message_post devuelve el id del mensaje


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
STAGES = [
    {"id": 1, "name": "New"},
    {"id": 2, "name": "Qualified"},
    {"id": 3, "name": "Proposition"},
    {"id": 4, "name": "Won"},
]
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
            "crm.lead": [dict(OPORTUNIDAD)],
            "crm.stage": STAGES,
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
    assert sorted(tools) == [
        "actualizar_oportunidad",
        "buscar_clientes",
        "crear_oportunidad",
        "eliminar_oportunidad",
        "listar_oportunidades",
        "obtener_cliente",
    ]
    assert tools["buscar_clientes"].description.startswith("Busca empresas cliente")
    texto = tools["buscar_clientes"].input_schema["properties"]["texto"]
    assert texto["description"] == "Nombre, parte del nombre o RUT de la empresa cliente."
    etapa = tools["listar_oportunidades"].input_schema["properties"]["etapa"]
    assert "ganada" in json.dumps(etapa)
    crear = tools["crear_oportunidad"].input_schema
    assert sorted(crear["required"]) == ["cliente_id", "monto_esperado", "nombre"]
    assert crear["properties"]["monto_esperado"]["exclusiveMinimum"] == 0
    assert "pídeselo" in tools["crear_oportunidad"].description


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


async def test_crear_oportunidad_creates_it_in_the_given_stage() -> None:
    odoo = fake_odoo()
    arguments = {
        "cliente_id": 12,
        "nombre": " Licencias anuales ",
        "monto_esperado": 3_200_000,
        "etapa": "calificada",
    }
    is_error, data = await call(odoo, "crear_oportunidad", arguments)
    assert not is_error
    assert (
        "create",
        "crm.lead",
        {
            "type": "opportunity",
            "partner_id": 12,
            "name": "Licencias anuales",
            "expected_revenue": 3_200_000,
            "stage_id": 2,
        },
    ) in odoo.calls
    assert data["oportunidad"]["etapa"] == "calificada"
    assert data["odoo_refs"] == ["res.partner:12", "crm.lead:50"]


async def test_crear_oportunidad_defaults_to_new_stage() -> None:
    odoo = fake_odoo()
    _, data = await call(
        odoo, "crear_oportunidad", {"cliente_id": 12, "nombre": "Soporte", "monto_esperado": 1}
    )
    assert data["oportunidad"]["etapa"] == "nueva"


async def test_actualizar_oportunidad_writes_changes_and_posts_note() -> None:
    odoo = fake_odoo()
    arguments = {
        "oportunidad_id": 44,
        "etapa": "calificada",
        "monto_esperado": 9_000_000,
        "nota": "Cliente pidió una demo.",
    }
    is_error, data = await call(odoo, "actualizar_oportunidad", arguments)
    assert not is_error
    assert ("write", "crm.lead", [44], {"stage_id": 2, "expected_revenue": 9_000_000}) in odoo.calls
    assert (
        "call",
        "crm.lead",
        "message_post",
        [44],
        {
            "body": "Cliente pidió una demo.",
            "message_type": "comment",
            "subtype_xmlid": "mail.mt_note",
        },
    ) in odoo.calls
    assert data["oportunidad"]["etapa"] == "calificada"
    assert data["oportunidad"]["monto_esperado"] == 9_000_000
    assert data["nota_agregada"] is True
    assert data["odoo_refs"] == ["crm.lead:44", "mail.message:700"]


async def test_actualizar_oportunidad_with_only_a_note_does_not_write() -> None:
    odoo = fake_odoo()
    _, data = await call(odoo, "actualizar_oportunidad", {"oportunidad_id": 44, "nota": "Llamar."})
    assert not any(c[0] == "write" for c in odoo.calls)
    assert data["oportunidad"]["etapa"] == "propuesta"


async def test_eliminar_oportunidad_is_rejected_by_odoo_permissions() -> None:
    """Defensa en profundidad: aunque llegara una invocación, agente_api no puede eliminar."""
    is_error, text = await call(fake_odoo(), "eliminar_oportunidad", {"oportunidad_id": 44})
    assert is_error
    assert text.endswith("Odoo no permite eliminar oportunidades al usuario del agente.")


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        ("obtener_cliente", {"cliente_id": 999}, "No existe un cliente con id 999."),
        ("listar_oportunidades", {"cliente_id": 999}, "No existe un cliente con id 999."),
        ("buscar_clientes", {"texto": "a"}, "at least 2 characters"),
        ("listar_oportunidades", {"cliente_id": 12, "etapa": "perdida"}, "etapa"),
        (
            "crear_oportunidad",
            {"cliente_id": 999, "nombre": "X1Y", "monto_esperado": 10},
            "No existe un cliente con id 999.",
        ),
        (
            "crear_oportunidad",
            {"cliente_id": 12, "nombre": "Soporte", "monto_esperado": -5},
            "greater than 0",
        ),
        ("crear_oportunidad", {"cliente_id": 12, "monto_esperado": 10}, "nombre"),
        (
            "actualizar_oportunidad",
            {"oportunidad_id": 999, "etapa": "nueva"},
            "No existe una oportunidad con id 999.",
        ),
        (
            "actualizar_oportunidad",
            {"oportunidad_id": 44},
            "Indica al menos un cambio: etapa, monto_esperado o nota.",
        ),
        ("actualizar_oportunidad", {"oportunidad_id": 44, "monto_esperado": 0}, "greater than 0"),
    ],
)
async def test_errors_are_readable(tool: str, arguments: dict, expected: str) -> None:
    is_error, text = await call(fake_odoo(), tool, arguments)
    assert is_error
    assert expected in text
