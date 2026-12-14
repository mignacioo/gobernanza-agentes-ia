"""Datos propios de las pruebas de integración en el Odoo local.

Las pruebas que escriben en Odoo usan una empresa aparte (``PRUEBA-INT-CRM``) para no alterar
los datos ficticios de ``scripts/seed_odoo.py``. ``agente_api`` no puede eliminar, así que lo
que crean se archiva (oportunidades) o se cancela (facturas en borrador).
"""

from odoo_client import OdooClient

TEST_COMPANY_REF = "PRUEBA-INT-CRM"


def ensure_test_company(odoo: OdooClient) -> int:
    """Id de la empresa de pruebas: se busca y, si no existe, se crea (idempotente)."""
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
