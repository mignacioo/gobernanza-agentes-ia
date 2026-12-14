"""Configuración del agente.

El agente solo conoce la dirección del gateway, su identificación y el proveedor del modelo:
no sabe nada de Odoo ni de los servidores MCP (RS-GW-01).
"""

from pathlib import Path

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AgentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AGENT_", env_file=".env", extra="ignore")

    gateway_url: str = "http://127.0.0.1:8080/mcp"
    agent_id_header: str = "X-Agent-Id"
    prompt_path: Path = Path("config/agent_prompt.md")
    # Máximo de rondas de invocaciones de herramientas por mensaje del usuario (evita bucles).
    max_tool_iterations: int = Field(5, ge=1, le=20)
    # Segundos máximos de espera para cada solicitud al gateway.
    gateway_timeout: float = Field(60.0, gt=0)
    # Se lee de LLM_PROVIDER (sin prefijo), también desde .env.
    llm_provider: str = Field(
        "gemini", validation_alias=AliasChoices("LLM_PROVIDER", "AGENT_LLM_PROVIDER")
    )
