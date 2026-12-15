"""Configuración del panel, leída de variables de entorno con prefijo ``PANEL_``."""

from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_USERS_PATH = Path("config/users.yaml")


class PanelSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PANEL_", env_file=".env", extra="ignore", populate_by_name=True
    )

    # Firma la cookie de sesión (RS-SEC-01: solo en .env). Sin ella el panel no se monta.
    secret_key: SecretStr = SecretStr("")
    users_path: Path = DEFAULT_USERS_PATH
    # Minutos de inactividad tras los que la sesión expira.
    session_minutes: int = Field(30, ge=1, le=24 * 60)
    # Bloqueo por intentos fallidos (amenaza PA-01 de docs/amenazas.md).
    max_failed_logins: int = Field(5, ge=1)
    lockout_minutes: int = Field(15, ge=1)
    # Dirección de Odoo para enlazar los registros de una solicitud (#51). Por defecto, la misma
    # ODOO_URL de los servidores MCP; PANEL_ODOO_URL la reemplaza si el navegador usa otra.
    odoo_url: str = Field(
        "http://localhost:8069",
        validation_alias=AliasChoices("PANEL_ODOO_URL", "ODOO_URL", "odoo_url"),
    )
