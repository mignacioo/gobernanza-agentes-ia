"""Usuarios del panel: ``config/users.yaml`` con contraseña cifrada con bcrypt y rol.

Formato::

    users:
      ana.supervisora:
        password_hash: "$2b$12$..."
        role: supervisor

El archivo nunca guarda contraseñas en claro: el hash lo genera ``scripts/crear_usuario.py``.
"""

from enum import StrEnum
from pathlib import Path
from typing import Annotated

import bcrypt
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from common.config import ConfigError, format_validation_errors

# bcrypt solo considera los primeros 72 bytes; una contraseña más larga se rechaza.
MAX_PASSWORD_BYTES = 72
MIN_PASSWORD_LENGTH = 12
DEFAULT_ROUNDS = 12

Username = Annotated[str, Field(pattern=r"^[a-z][a-z0-9._-]*$", max_length=64)]


class Role(StrEnum):
    SUPERVISOR = "supervisor"
    AUDITOR = "auditor"
    ADMIN = "admin"


class User(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    password_hash: str = Field(pattern=r"^\$2[aby]\$\d{2}\$.{53}$")
    role: Role


class UsersConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    users: dict[Username, User] = Field(default_factory=dict)


def load_users(path: str | Path) -> UsersConfig:
    """Lee y valida el archivo; lanza ``ConfigError`` con un mensaje legible si falla."""
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"{path}: no existe el archivo") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: no es un YAML válido ({exc})") from exc
    try:
        return UsersConfig.model_validate(raw if raw is not None else {})
    except ValidationError as exc:
        raise ConfigError(format_validation_errors(path, exc)) from exc


def check_password_policy(password: str) -> None:
    """Lanza ``ValueError`` si la contraseña es muy corta o supera el límite de bcrypt."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"la contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres")
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise ValueError(f"la contraseña no puede superar {MAX_PASSWORD_BYTES} bytes")


def hash_password(password: str, rounds: int = DEFAULT_ROUNDS) -> str:
    """Hash bcrypt de la contraseña (con sal aleatoria)."""
    check_password_policy(password)
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=rounds)).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    """Compara en tiempo constante; una contraseña fuera de límites nunca coincide."""
    data = password.encode("utf-8")
    if not data or len(data) > MAX_PASSWORD_BYTES:
        return False
    try:
        return bcrypt.checkpw(data, password_hash.encode("ascii"))
    except ValueError:
        return False


def save_user(path: str | Path, username: str, password_hash: str, role: Role) -> None:
    """Agrega o reemplaza un usuario en el archivo, validando el resultado completo."""
    path = Path(path)
    current = load_users(path).users if path.exists() else {}
    users = {**current, username: User(password_hash=password_hash, role=role)}
    try:
        config = UsersConfig.model_validate({"users": users})
    except ValidationError as exc:
        raise ConfigError(format_validation_errors(path, exc)) from exc
    data = {"users": {name: user.model_dump(mode="json") for name, user in config.users.items()}}
    header = (
        "# Usuarios del panel (#50). Generado con scripts/crear_usuario.py: no edites los hashes\n"
        "# a mano. Roles: supervisor, auditor, admin. Nunca guardes contraseñas en claro.\n"
    )
    body = yaml.safe_dump(data, allow_unicode=True, sort_keys=True)
    path.write_text(header + body, encoding="utf-8")
