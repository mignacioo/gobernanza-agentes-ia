"""Punto de entrada: ``uv run python -m gateway`` (por defecto en 127.0.0.1:8080)."""

import logging

import uvicorn

from gateway.app import create_app
from gateway.settings import GatewaySettings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
settings = GatewaySettings()
uvicorn.run(create_app(settings), host=settings.host, port=settings.port)
