"""Configuración del gateway, leída de variables de entorno con prefijo ``GATEWAY_``."""

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from common.config import DEFAULT_MCP_SERVERS_PATH
from gateway.db import DEFAULT_DB_PATH
from gateway.decision_log import DEFAULT_DECISIONS_LOG
from gateway.policy import DEFAULT_POLICIES_PATH

# El gateway solo escucha en el equipo local (amenaza GW-06 de docs/amenazas.md).
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


class GatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GATEWAY_", env_file=".env", extra="ignore")

    host: str = "127.0.0.1"
    port: int = Field(8080, ge=1, le=65535)
    # Encabezado HTTP con el que el agente se identifica en la conexión MCP.
    agent_id_header: str = "X-Agent-Id"
    mcp_servers_path: Path = DEFAULT_MCP_SERVERS_PATH
    policies_path: Path = DEFAULT_POLICIES_PATH
    # Segundos máximos de espera para arrancar un servidor y para cada invocación.
    downstream_timeout: float = Field(30.0, gt=0)
    # Base SQLite con la cola de aprobaciones (ADR-004); git ignora data/.
    db_path: Path = DEFAULT_DB_PATH
    # Horas que tiene un supervisor para decidir antes de que la solicitud expire.
    approval_ttl_hours: float = Field(24.0, gt=0)
    # Registro JSON de cada decisión (permitida, bloqueada, pendiente...); git ignora logs/.
    decisions_log_path: Path = DEFAULT_DECISIONS_LOG

    @field_validator("host")
    @classmethod
    def only_localhost(cls, host: str) -> str:
        if host not in LOCAL_HOSTS:
            raise ValueError(f"el gateway solo puede escuchar en {', '.join(LOCAL_HOSTS)}")
        return host
