"""Prueba de humo: los paquetes se pueden importar."""

import importlib

import pytest

PACKAGES = [
    "odoo_client",
    "mcp_servers",
    "mcp_servers.crm",
    "mcp_servers.invoicing",
    "gateway",
    "panel",
    "agent",
    "common",
]


@pytest.mark.parametrize("name", PACKAGES)
def test_package_is_importable(name: str) -> None:
    """Cada paquete de src/ se importa sin errores."""
    importlib.import_module(name)
