"""Punto de entrada: ``uv run python -m gateway`` (por defecto en 127.0.0.1:8080)."""

import logging
import sys

import uvicorn

from common.config import ConfigError
from gateway.app import create_app
from gateway.masking.vault import VaultError
from gateway.settings import GatewaySettings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
settings = GatewaySettings()
try:
    app = create_app(settings)
except (ConfigError, VaultError) as exc:
    # Configuración inválida o sin VAULT_KEY: el gateway no arranca (falla cerrada, #46).
    sys.exit(f"El gateway no arrancó: {exc}")
uvicorn.run(app, host=settings.host, port=settings.port)
