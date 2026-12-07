"""Cliente de Odoo para los servidores MCP (API JSON-2, ver ADR-005)."""

# Reexporta lo público para poder escribir "from odoo_client import OdooClient" en vez de
# "from odoo_client.client import OdooClient".
from odoo_client.client import OdooClient
from odoo_client.config import OdooSettings
from odoo_client.errors import (
    OdooAuthError,
    OdooError,
    OdooNotFoundError,
    OdooPermissionError,
)

# __all__ declara qué nombres forman la interfaz pública del paquete.
__all__ = [
    "OdooAuthError",
    "OdooClient",
    "OdooError",
    "OdooNotFoundError",
    "OdooPermissionError",
    "OdooSettings",
]
