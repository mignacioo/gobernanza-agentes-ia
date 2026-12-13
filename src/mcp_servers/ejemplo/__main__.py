"""Punto de entrada: ``python -m mcp_servers.ejemplo`` (transporte stdio).

El nombre de la sección se toma de ``MCP_SERVER_NAME``, para poder declarar el mismo módulo
dos veces con prefijos y herramientas distintos en las pruebas del gateway.
"""

import os

from common.config import SERVER_NAME_ENV
from mcp_servers.common import build_server
from mcp_servers.ejemplo import TOOLS

build_server(os.environ.get(SERVER_NAME_ENV, "ejemplo"), TOOLS).run()
