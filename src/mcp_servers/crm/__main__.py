"""Punto de entrada: ``python -m mcp_servers.crm`` (transporte stdio; lo lanza el gateway)."""

import logging

from mcp_servers.common import build_server
from mcp_servers.crm.server import create_tools
from odoo_client import OdooClient, OdooSettings

# httpx registra cada solicitud a Odoo en INFO; en la consola del gateway solo interesan
# las advertencias y los errores.
logging.getLogger("httpx").setLevel(logging.WARNING)

build_server("crm", create_tools(OdooClient(OdooSettings()))).run()
