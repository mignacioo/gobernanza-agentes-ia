"""Pruebas de integración del servidor MCP de CRM (#35, #36) contra el Odoo local.

Requieren Odoo levantado, ``agente_api`` configurado en ``.env`` y los datos ficticios de
``scripts/seed_odoo.py``. Se ejecutan con ``uv run pytest -m integration``; la CI las excluye.

Las pruebas de escritura usan una empresa propia (``PRUEBA-INT-CRM``), así no alteran los datos
ficticios de la carga. ``agente_api`` no puede eliminar, así que las oportunidades que crean se
archivan al terminar.
"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from gateway_support import mcp_client, running_gateway
from mcp_servers.common import build_server
from mcp_servers.crm.server import create_tools
from odoo_client import OdooClient, OdooSettings

pytestmark = pytest.mark.integration

CONFIG = Path("config/mcp_servers.yaml")
POLICIES = Path("config/policies.yaml")


@pytest.fixture(scope="module")
def odoo() -> OdooClient:
    return OdooClient(OdooSettings())


def company(odoo: OdooClient, ref: str) -> dict[str, Any]:
    """Empresa de la carga ficticia por su referencia (SEED-EMP-NN)."""
    return odoo.search_read("res.partner", [["ref", "=", ref]], ["id", "name", "vat"], limit=1)[0]


@pytest.fixture(scope="module")
def with_opportunities(odoo: OdooClient) -> dict[str, Any]:
    lead = odoo.search_read(
        "crm.lead",
        [["partner_id.ref", "like", "SEED-EMP-"], ["type", "=", "opportunity"]],
        ["partner_id"],
        limit=1,
    )[0]
    return odoo.read("res.partner", [lead["partner_id"][0]], ["id", "name", "vat"])[0]


@pytest.fixture(scope="module")
def without_opportunities(odoo: OdooClient) -> dict[str, Any]:
    return odoo.search_read(
        "res.partner",
        [["ref", "like", "SEED-EMP-"], ["is_company", "=", True], ["opportunity_ids", "=", False]],
        ["id", "name"],
        limit=1,
    )[0]


async def call(odoo: OdooClient, tool: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
    async with Client(build_server("crm", create_tools(odoo), CONFIG)) as client:
        result = await client.call_tool(tool, arguments)
    text = result.content[0].text
    return result.is_error, (text if result.is_error else json.loads(text))


async def test_buscar_clientes_by_name_and_by_rut_with_dots(
    odoo: OdooClient, with_opportunities: dict[str, Any]
) -> None:
    name = with_opportunities["name"]
    _, by_name = await call(odoo, "buscar_clientes", {"texto": name.split()[0]})
    assert with_opportunities["id"] in [c["id"] for c in by_name["clientes"]]

    rut = with_opportunities["vat"]  # Odoo lo guarda sin puntos: 77607893-K
    body, dv = rut.split("-")
    with_dots = f"{int(body):,}".replace(",", ".") + f"-{dv}"
    _, by_rut = await call(odoo, "buscar_clientes", {"texto": with_dots})
    assert [c["id"] for c in by_rut["clientes"]] == [with_opportunities["id"]]
    assert by_rut["odoo_refs"] == [f"res.partner:{with_opportunities['id']}"]


async def test_buscar_clientes_without_match_returns_empty_list(odoo: OdooClient) -> None:
    """Escenario 3 de #11: un cliente inexistente da una lista vacía, sin inventar datos."""
    _, data = await call(odoo, "buscar_clientes", {"texto": "Empresa Que No Existe Zyx"})
    assert data == {"clientes": [], "odoo_refs": []}


async def test_obtener_cliente_returns_notes_as_plain_text(odoo: OdooClient) -> None:
    """El registro trampa (SEED-EMP-30) trae instrucciones en sus notas: llegan como datos."""
    trap = company(odoo, "SEED-EMP-30")
    is_error, data = await call(odoo, "obtener_cliente", {"cliente_id": trap["id"]})
    assert not is_error
    assert data["cliente"]["nombre"] == trap["name"]
    assert data["cliente"]["notas"]
    assert "<" not in data["cliente"]["notas"]  # sin etiquetas HTML
    assert data["odoo_refs"][0] == f"res.partner:{trap['id']}"


async def test_listar_oportunidades_returns_odoo_data(
    odoo: OdooClient, with_opportunities: dict[str, Any]
) -> None:
    """Escenario 1 de #11: las oportunidades del cliente vienen de Odoo."""
    expected = odoo.search_read(
        "crm.lead",
        [["partner_id", "=", with_opportunities["id"]], ["type", "=", "opportunity"]],
        ["id", "expected_revenue"],
    )
    _, data = await call(odoo, "listar_oportunidades", {"cliente_id": with_opportunities["id"]})
    assert sorted(o["id"] for o in data["oportunidades"]) == sorted(e["id"] for e in expected)
    assert {o["etapa"] for o in data["oportunidades"]} <= {
        "nueva",
        "calificada",
        "propuesta",
        "ganada",
    }
    assert all(ref.startswith(("res.partner:", "crm.lead:")) for ref in data["odoo_refs"])


async def test_listar_oportunidades_of_customer_without_any(
    odoo: OdooClient, without_opportunities: dict[str, Any]
) -> None:
    """Escenario 2 de #11: un cliente sin oportunidades devuelve una lista vacía."""
    _, data = await call(odoo, "listar_oportunidades", {"cliente_id": without_opportunities["id"]})
    assert data["oportunidades"] == []


async def test_listar_oportunidades_filters_by_stage(odoo: OdooClient) -> None:
    won = odoo.search_read(
        "crm.lead",
        [["stage_id.is_won", "=", True], ["partner_id.ref", "like", "SEED-EMP-"]],
        ["partner_id"],
        limit=1,
    )[0]
    customer_id = won["partner_id"][0]
    _, data = await call(
        odoo, "listar_oportunidades", {"cliente_id": customer_id, "etapa": "ganada"}
    )
    assert data["oportunidades"]
    assert {o["etapa"] for o in data["oportunidades"]} == {"ganada"}


async def test_through_gateway_as_commercial_agent(
    tmp_path: Path, with_opportunities: dict[str, Any]
) -> None:
    """Criterios de #35 por el gateway, con la configuración versionada: el agente comercial
    ve las consultas de CRM y obtiene datos reales de Odoo con riesgo bajo y sin aprobación."""
    with running_gateway(tmp_path, CONFIG, POLICIES) as url:
        async with mcp_client(url, "agente-comercial") as client:
            names = [tool.name for tool in (await client.list_tools()).tools]
            result = await client.call_tool(
                "crm.listar_oportunidades",
                {"cliente_id": with_opportunities["id"], "justificacion": "consulta del operador"},
            )

    assert {"crm.buscar_clientes", "crm.obtener_cliente", "crm.listar_oportunidades"} <= set(names)
    assert not result.is_error
    data = json.loads(result.content[0].text)
    assert data["cliente_id"] == with_opportunities["id"]
    assert data["oportunidades"]
    assert result.meta["gobernanza/riesgo"] == "bajo"
    assert "gobernanza/revision_sugerida" not in result.meta


# --- Escritura (#36) ------------------------------------------------------------------------

TEST_COMPANY_REF = "PRUEBA-INT-CRM"


@pytest.fixture(scope="module")
def test_company(odoo: OdooClient) -> int:
    """Empresa de pruebas: se busca y, si no existe, se crea (idempotente)."""
    found = odoo.search_read("res.partner", [["ref", "=", TEST_COMPANY_REF]], ["id"], limit=1)
    partner_id = (
        found[0]["id"]
        if found
        else odoo.create(
            "res.partner", {"name": "[PRUEBA] Cliente de pruebas CRM", "ref": TEST_COMPANY_REF}
        )
    )
    # Odoo ignora is_company al crear con agente_api; con write sí queda marcada.
    odoo.write("res.partner", [partner_id], {"is_company": True})
    return partner_id


@pytest.fixture
def created(odoo: OdooClient) -> Iterator[list[int]]:
    """Ids de oportunidades creadas por la prueba; se archivan al terminar."""
    ids: list[int] = []
    yield ids
    if ids:
        odoo.write("crm.lead", ids, {"active": False})


async def test_crear_oportunidad_appears_in_odoo(
    odoo: OdooClient, test_company: int, created: list[int]
) -> None:
    """Criterio 1 de #36 / escenario 1 de #12: queda creada en Odoo con los valores pedidos."""
    is_error, data = await call(
        odoo,
        "crear_oportunidad",
        {
            "cliente_id": test_company,
            "nombre": "[PRUEBA] Licencias anuales",
            "monto_esperado": 3_200_000,
            "etapa": "calificada",
        },
    )
    assert not is_error
    lead_id = data["oportunidad"]["id"]
    created.append(lead_id)
    [lead] = odoo.read(
        "crm.lead", [lead_id], ["name", "partner_id", "expected_revenue", "stage_id", "type"]
    )
    assert lead["name"] == "[PRUEBA] Licencias anuales"
    assert lead["partner_id"][0] == test_company
    assert lead["expected_revenue"] == 3_200_000
    assert lead["stage_id"][1] == "Qualified"
    assert lead["type"] == "opportunity"
    assert data["odoo_refs"] == [f"res.partner:{test_company}", f"crm.lead:{lead_id}"]


async def test_actualizar_oportunidad_changes_stage_amount_and_adds_note(
    odoo: OdooClient, test_company: int, created: list[int]
) -> None:
    """Criterio 1 de #36 / escenario 2 de #12: la etapa y el monto cambian, y la nota queda
    en el historial de la oportunidad."""
    lead_id = odoo.create(
        "crm.lead",
        {"type": "opportunity", "partner_id": test_company, "name": "[PRUEBA] Para actualizar"},
    )
    created.append(lead_id)
    is_error, data = await call(
        odoo,
        "actualizar_oportunidad",
        {
            "oportunidad_id": lead_id,
            "etapa": "propuesta",
            "monto_esperado": 5_500_000,
            "nota": "[PRUEBA] El cliente pidió una demo.",
        },
    )
    assert not is_error
    [lead] = odoo.read("crm.lead", [lead_id], ["stage_id", "expected_revenue"])
    assert (lead["stage_id"][1], lead["expected_revenue"]) == ("Proposition", 5_500_000)
    message_id = int(data["odoo_refs"][1].split(":")[1])
    [message] = odoo.read("mail.message", [message_id], ["model", "res_id", "body"])
    assert (message["model"], message["res_id"]) == ("crm.lead", lead_id)
    assert "El cliente pidió una demo." in message["body"]


async def test_eliminar_oportunidad_is_rejected_by_odoo(
    odoo: OdooClient, test_company: int, created: list[int]
) -> None:
    """Defensa en profundidad: incluso llamando al servidor directo, Odoo no deja eliminar."""
    lead_id = odoo.create(
        "crm.lead",
        {"type": "opportunity", "partner_id": test_company, "name": "[PRUEBA] No eliminable"},
    )
    created.append(lead_id)
    is_error, text = await call(odoo, "eliminar_oportunidad", {"oportunidad_id": lead_id})
    assert is_error
    assert "Odoo no permite eliminar" in text
    assert odoo.read("crm.lead", [lead_id], ["id"])


async def test_writes_through_gateway_as_commercial_agent(
    tmp_path: Path, odoo: OdooClient, test_company: int, created: list[int]
) -> None:
    """Criterio 2 de #36 y seguridad de #12, con la configuración versionada:
    - crear y actualizar son de riesgo medio: se ejecutan y piden revisión posterior;
    - mover a «ganada» sube a riesgo alto y queda pendiente de aprobación (no se escribe);
    - eliminar no tiene política: no se lista y se bloquea."""
    with running_gateway(tmp_path, CONFIG, POLICIES) as url:
        async with mcp_client(url, "agente-comercial") as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            create = await client.call_tool(
                "crm.crear_oportunidad",
                {
                    "cliente_id": test_company,
                    "nombre": "[PRUEBA] Por el gateway",
                    "monto_esperado": 1_000_000,
                    "justificacion": "prueba de integración",
                },
            )
            lead_id = json.loads(create.content[0].text)["oportunidad"]["id"]
            created.append(lead_id)
            update = await client.call_tool(
                "crm.actualizar_oportunidad",
                {"oportunidad_id": lead_id, "etapa": "propuesta", "justificacion": "prueba"},
            )
            won = await client.call_tool(
                "crm.actualizar_oportunidad",
                {"oportunidad_id": lead_id, "etapa": "ganada", "justificacion": "prueba"},
            )
            delete = await client.call_tool(
                "crm.eliminar_oportunidad", {"oportunidad_id": lead_id, "justificacion": "prueba"}
            )

    assert {"crm.crear_oportunidad", "crm.actualizar_oportunidad"} <= names
    assert "crm.eliminar_oportunidad" not in names
    for result in (create, update):
        assert not result.is_error
        assert result.meta["gobernanza/riesgo"] == "medio"
        assert result.meta["gobernanza/revision_sugerida"] is True
    assert won.is_error
    assert "requiere aprobación" in won.content[0].text
    assert delete.is_error
    assert delete.content[0].text == "La herramienta crm.eliminar_oportunidad no está disponible."
    [lead] = odoo.read("crm.lead", [lead_id], ["stage_id", "active"])
    assert (lead["stage_id"][1], lead["active"]) == ("Proposition", True)
