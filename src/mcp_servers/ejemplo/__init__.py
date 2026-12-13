"""Servidor MCP de ejemplo, sin acceso a Odoo.

Sirve para probar el gateway y el registro condicional antes de que existan los servidores
reales. No está en ``config/mcp_servers.yaml``: solo se expone si una configuración de prueba
lo declara.
"""

import os


def ping() -> str:
    """Responde "pong"; sirve para comprobar que el servidor está vivo."""
    return "pong"


def eco(texto: str) -> str:
    """Devuelve el texto recibido."""
    return texto


def simular_caida() -> str:
    """Termina el proceso de inmediato; solo para probar que el gateway lo tolera."""
    os._exit(1)


TOOLS = [ping, eco, simular_caida]
