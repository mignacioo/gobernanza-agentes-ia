"""Pruebas de integración de OdooClient contra el Odoo local (Docker).

Requieren Odoo levantado y ``ODOO_URL``, ``ODOO_DB`` y ``ODOO_API_KEY`` del usuario técnico
en ``.env``. Se ejecutan con ``uv run pytest -m integration``; la CI las excluye.
"""

from collections.abc import Iterator

import pytest
from pydantic import SecretStr

from odoo_client import (
    OdooAuthError,
    OdooClient,
    OdooNotFoundError,
    OdooPermissionError,
    OdooSettings,
)

# pytestmark aplica la marca a todas las pruebas de este archivo, sin repetir el decorador
# @pytest.mark.integration en cada una.
pytestmark = pytest.mark.integration

PREFIX = "[PRUEBA CLIENTE]"  # Marca los registros que crean estas pruebas (datos ficticios)


# Un fixture prepara algo que las pruebas reciben como parámetro: pytest ve que una prueba
# pide "odoo" y le entrega lo que devuelve esta función.
# scope="module": se crea una vez para todo el archivo. "yield" entrega el cliente y, al
# terminar todas las pruebas, continúa la función, con lo que el "with" cierra la conexión.
@pytest.fixture(scope="module")
def odoo() -> Iterator[OdooClient]:
    """Cliente conectado al Odoo local con la API key de ``.env``."""
    with OdooClient() as client:
        yield client


def test_search_read_partners(odoo: OdooClient) -> None:
    """El usuario técnico puede leer contactos."""
    partners = odoo.search_read("res.partner", fields=["id", "name"], limit=5)
    assert isinstance(partners, list)
    # "<=" entre conjuntos significa "es subconjunto de": cada contacto trae al menos id y
    # name. all(...) es True si la condición se cumple para todos los elementos.
    assert all({"id", "name"} <= set(partner) for partner in partners)


def test_create_read_and_write_lead(odoo: OdooClient) -> None:
    """Crea una oportunidad, la modifica y comprueba los cambios al leerla."""
    lead_id = odoo.create("crm.lead", {"name": f"{PREFIX} Oportunidad"})
    # 2_000_000: el "_" solo separa miles para leer mejor; Python lo ignora.
    assert odoo.write("crm.lead", [lead_id], {"expected_revenue": 2_000_000}) is True

    # Desempaquetado: read devuelve una lista; "[lead] = ..." exige que tenga exactamente
    # un elemento y lo guarda en lead (si hubiera 0 o 2, lanza ValueError).
    [lead] = odoo.read("crm.lead", [lead_id], ["name", "expected_revenue"])
    assert lead["name"] == f"{PREFIX} Oportunidad"
    assert lead["expected_revenue"] == 2_000_000


def test_unlink_without_permission_raises_permission_error(odoo: OdooClient) -> None:
    """Criterio de aceptación: un intento sin permisos lanza OdooPermissionError."""
    lead_id = odoo.create("crm.lead", {"name": f"{PREFIX} No eliminable"})
    with pytest.raises(OdooPermissionError) as caught:
        odoo.call("crm.lead", "unlink", ids=[lead_id])
    assert caught.value.status_code == 403


def test_unknown_model_raises_not_found(odoo: OdooClient) -> None:
    """Un modelo inexistente lanza OdooNotFoundError."""
    with pytest.raises(OdooNotFoundError):
        odoo.search_read("modelo.inexistente")


def test_invalid_api_key_raises_auth_error() -> None:
    """Una API key inválida lanza OdooAuthError."""
    # .model_copy NO valida los valores nuevos: hay que un SecretStr, no un str.
    settings = OdooSettings().model_copy(update={"api_key": SecretStr("clave-invalida")})
    # Un "with" puede abrir dos contextos separados por coma: el cliente y pytest.raises.
    with OdooClient(settings) as client, pytest.raises(OdooAuthError):
        client.search_read("res.partner", limit=1)
