"""Carga y validación de ``config/mcp_servers.yaml``.

El archivo declara qué servidores MCP lanza el gateway y qué herramientas expone cada uno.
Se valida con pydantic al iniciar: si algo está mal, se lanza ``ConfigError`` con un mensaje
que indica el archivo y el campo, y el componente no arranca (RS-VAL-01).

Reglas de seguridad que aplica la validación:

- **Solo servidores propios** (RS-MCP-01): el comando debe ejecutar un módulo del paquete
  ``mcp_servers`` con ``python -m``. Un ``npx``, un binario externo o un módulo de otro
  paquete se rechazan.
- **Lista explícita de herramientas** (RS-POL-01): solo lo declarado en ``tools`` se puede
  registrar. ``check_declared_tools`` además detecta herramientas declaradas que el servidor
  no implementa.
"""

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Annotated, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

DEFAULT_MCP_SERVERS_PATH = Path("config/mcp_servers.yaml")

# Variables que el gateway define al lanzar cada servidor MCP como subproceso: la ruta del
# YAML que está usando y el nombre de la sección del servidor.
CONFIG_PATH_ENV = "MCP_SERVERS_CONFIG"
SERVER_NAME_ENV = "MCP_SERVER_NAME"

# Nombres en minúsculas con guion bajo: "crm", "buscar_clientes". Evita espacios, puntos
# (el punto separa prefijo y herramienta) y caracteres que confundan al agente.
Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$", max_length=64)]

OWN_PACKAGE = "mcp_servers"
# Módulo propio: "mcp_servers.crm", "mcp_servers.invoicing.server"…
OWN_MODULE = re.compile(rf"{OWN_PACKAGE}(\.[a-z][a-z0-9_]*)+")
# Formas aceptadas de lanzar Python; el módulo va después de "-m".
ALLOWED_LAUNCHERS = (("uv", "run", "python"), ("python",))

# Traducción de los errores más comunes de pydantic a mensajes en español.
ERROR_MESSAGES = {
    "extra_forbidden": "campo desconocido",
    "missing": "falta este campo obligatorio",
    "string_pattern_mismatch": (
        "formato inválido: usa minúsculas, números y guion bajo, empezando por una letra"
    ),
    "string_type": "debe ser un texto",
    "list_type": "debe ser una lista",
    "dict_type": "debe ser un mapa de nombre: valor",
    "too_short": "no puede estar vacío",
    "enum": "valor no permitido",
    "literal_error": "valor no permitido",
    "bool_parsing": "debe ser true o false",
    "float_parsing": "debe ser un número",
}


class ConfigError(Exception):
    """La configuración no existe, no es YAML válido o no cumple el esquema."""


class McpServerConfig(BaseModel):
    """Un servidor MCP propio y las herramientas que puede exponer."""

    # extra="forbid": un campo desconocido (por ejemplo, un error de tipeo como "tool")
    # es un error, en vez de ignorarse en silencio. frozen=True: inmutable tras cargarse.
    model_config = ConfigDict(extra="forbid", frozen=True)

    command: list[str] = Field(min_length=1)
    prefix: Identifier
    tools: list[Identifier] = Field(default_factory=list)  # Vacía = no expone nada

    @field_validator("command")
    @classmethod
    def only_own_servers(cls, command: list[str]) -> list[str]:
        """Exige ``<lanzador> -m mcp_servers.<módulo>`` (RS-MCP-01)."""
        launcher, flag, module = tuple(command[:-2]), command[-2:-1], command[-1]
        if launcher not in ALLOWED_LAUNCHERS or flag != ["-m"] or not OWN_MODULE.fullmatch(module):
            raise ValueError(
                "solo se permiten servidores propios: el comando debe ser "
                f'["uv", "run", "python", "-m", "{OWN_PACKAGE}.<módulo>"]'
            )
        return command

    @field_validator("tools")
    @classmethod
    def unique_tools(cls, tools: list[str]) -> list[str]:
        """Rechaza herramientas repetidas, que suelen ser errores de edición."""
        repeated = sorted({tool for tool in tools if tools.count(tool) > 1})
        if repeated:
            raise ValueError(f"herramientas repetidas: {', '.join(repeated)}")
        return tools

    def qualified_tools(self) -> list[str]:
        """Nombres que ve el agente: ``<prefix>.<tool>`` (por ejemplo ``crm.buscar_clientes``)."""
        return [f"{self.prefix}.{tool}" for tool in self.tools]


class McpServersConfig(BaseModel):
    """Contenido completo de ``mcp_servers.yaml``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    servers: dict[Identifier, McpServerConfig]

    @model_validator(mode="after")
    def unique_prefixes(self) -> Self:
        """Dos servidores con el mismo prefijo producirían nombres de herramienta ambiguos."""
        prefixes = [server.prefix for server in self.servers.values()]
        repeated = sorted({prefix for prefix in prefixes if prefixes.count(prefix) > 1})
        if repeated:
            raise ValueError(f"prefijos repetidos entre servidores: {', '.join(repeated)}")
        return self


def load_mcp_servers_config(path: str | Path = DEFAULT_MCP_SERVERS_PATH) -> McpServersConfig:
    """Lee y valida el archivo; lanza ``ConfigError`` con un mensaje legible si falla."""
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"{path}: no existe el archivo") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: no es un YAML válido ({exc})") from exc

    try:
        return McpServersConfig.model_validate(raw if raw is not None else {})
    except ValidationError as exc:
        raise ConfigError(format_validation_errors(path, exc)) from exc


def check_declared_tools(
    server_name: str, server: McpServerConfig, available: Iterable[str]
) -> None:
    """Verifica que cada herramienta declarada exista en el servidor.

    La usa cada servidor MCP al arrancar (#29) con los nombres de las funciones que
    implementa. Una herramienta declarada pero inexistente detiene el arranque.
    """
    missing = sorted(set(server.tools) - set(available))
    if missing:
        raise ConfigError(
            f"servers.{server_name}.tools: el servidor no implementa {', '.join(missing)}"
        )


def format_validation_errors(path: Path, exc: ValidationError) -> str:
    """Convierte los errores de pydantic en una línea por campo: ``servers.crm.prefix: ...``."""
    lines = [f"{path}: configuración inválida"]
    for error in exc.errors():
        field = ".".join(str(part) for part in error["loc"]) or "(raíz)"
        message = ERROR_MESSAGES.get(error["type"], error["msg"].removeprefix("Value error, "))
        lines.append(f"  - {field}: {message}")
    return "\n".join(lines)
