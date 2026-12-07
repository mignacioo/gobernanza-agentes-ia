"""Configuración del cliente de Odoo, leída desde variables de entorno o ``.env``."""

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class OdooSettings(BaseSettings):
    """Datos de conexión a Odoo.


    Con ``env_prefix="ODOO_"`` cada atributo se lee de la variable ``ODOO_<NOMBRE>``:
    ``url`` de ``ODOO_URL``, ``api_key`` de ``ODOO_API_KEY``, etc. Los que tienen valor
    por defecto son opcionales en ``.env``.
    """

    model_config = SettingsConfigDict(env_prefix="ODOO_", env_file=".env", extra="ignore")

    url: str
    db: str
    api_key: SecretStr
    timeout: float = Field(default=10.0, gt=0)
    max_retries: int = Field(default=1, ge=0, le=5)
