"""Datos propios de las pruebas de integración en el Odoo local.

Las pruebas que escriben en Odoo usan una empresa aparte (``PRUEBA-INT-CRM``) para no alterar
los datos ficticios de ``scripts/seed_odoo.py``. ``agente_api`` no puede eliminar, así que lo
que crean se archiva (oportunidades) o se cancela (facturas).
"""

from common.rut import format_rut
from odoo_client import OdooClient

TEST_COMPANY_REF = "PRUEBA-INT-CRM"
# RUT ficticio con DV válido. La localización chilena exige RUT, país, tipo de contribuyente
# y giro para publicar una factura.
TEST_COMPANY_RUT = format_rut(77_000_038)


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
    chile = odoo.search_read("res.country", [["code", "=", "CL"]], ["id"], limit=1)[0]["id"]
    # Odoo ignora is_company al crear con agente_api; con write sí queda marcada.
    odoo.write(
        "res.partner",
        [partner_id],
        {
            "is_company": True,
            "vat": TEST_COMPANY_RUT,
            "country_id": chile,
            "l10n_cl_sii_taxpayer_type": "1",  # afecto a IVA (1ª categoría)
            "l10n_cl_activity_description": "Pruebas de integración",  # Giro
        },
    )
    return partner_id
