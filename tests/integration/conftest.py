"""Fixtures compartidos por las pruebas de integración que facturan (Facturación y aprobaciones).

Las oportunidades que se facturan son propias de las pruebas (empresa de
``tests/odoo_test_data.py``); al terminar, sus facturas se cancelan (las publicadas vuelven
antes a borrador) y las oportunidades se archivan, porque ``agente_api`` no puede eliminar.
"""

from collections.abc import Callable, Iterator

import pytest

from odoo_client import OdooClient, OdooSettings
from odoo_test_data import ensure_test_company


@pytest.fixture(scope="module")
def odoo() -> OdooClient:
    return OdooClient(OdooSettings())


@pytest.fixture(scope="module")
def test_company(odoo: OdooClient) -> int:
    return ensure_test_company(odoo)


@pytest.fixture
def make_lead(odoo: OdooClient, test_company: int) -> Iterator[Callable[..., int]]:
    """Crea oportunidades de prueba; al terminar cancela sus facturas y las archiva."""
    stages = {s["name"]: s["id"] for s in odoo.search_read("crm.stage", [], ["id", "name"])}
    created: list[int] = []

    def make(amount: float, stage: str = "Won") -> int:
        lead_id = odoo.create(
            "crm.lead",
            {
                "type": "opportunity",
                "partner_id": test_company,
                "name": f"[PRUEBA] Facturación {len(created) + 1}",
                "expected_revenue": amount,
                "stage_id": stages[stage],
            },
        )
        created.append(lead_id)
        return lead_id

    yield make
    origins = [f"crm.lead:{lead_id}" for lead_id in created]
    invoices = odoo.search_read(
        "account.move", [["invoice_origin", "in", origins], ["state", "!=", "cancel"]], ["state"]
    )
    posted = [i["id"] for i in invoices if i["state"] == "posted"]
    if posted:
        odoo.call("account.move", "button_draft", ids=posted)
    if invoices:
        odoo.call("account.move", "button_cancel", ids=[i["id"] for i in invoices])
    if created:
        odoo.write("crm.lead", created, {"active": False})
