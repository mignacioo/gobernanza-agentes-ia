"""Autenticación, sesión, roles y CSRF del panel (RS-AUT-01).

- **Sesión**: cookie firmada (``SessionMiddleware``) que guarda solo el nombre de usuario, la
  hora de la última actividad y el token CSRF. El rol se lee siempre de ``users.yaml``, nunca de
  la cookie. Tras ``session_minutes`` sin actividad la sesión expira.
- **Roles**: la dependencia ``require_role(...)`` se verifica en el servidor en cada ruta; ocultar
  un botón no es el control (amenaza PA-02).
- **CSRF**: todo formulario ``POST`` lleva ``csrf_token``, que debe coincidir con el de la sesión
  (amenaza PA-04).
- **Bloqueo**: tras ``max_failed_logins`` intentos fallidos el usuario queda bloqueado
  ``lockout_minutes`` (amenaza PA-01). Aplica también a nombres inexistentes, para no revelar
  qué usuarios existen.
- **Auditoría**: inicio y cierre de sesión, fallos, bloqueos y accesos denegados se registran
  sin contraseñas ni tokens (RS-AUD-02).
"""

import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated

from fastapi import Depends, Request

from panel.users import Role, UsersConfig, verify_password

audit_logger = logging.getLogger("panel.auditoria")

SESSION_USER = "usuario"
SESSION_SEEN = "ultima_actividad"
SESSION_CSRF = "csrf"
CSRF_FIELD = "csrf_token"

Clock = Callable[[], float]


class LoginRequired(Exception):
    """No hay sesión válida: se redirige al inicio de sesión."""


class Forbidden(Exception):
    """El usuario tiene sesión, pero su rol no permite la acción (403)."""


@dataclass(frozen=True)
class CurrentUser:
    username: str
    role: Role


class LoginResult(StrEnum):
    OK = "ok"
    INVALID = "invalido"
    LOCKED = "bloqueado"


def audit(event: str, username: str | None, **detail: object) -> None:
    """Registra un evento del panel. Nunca recibe contraseñas ni tokens."""
    extra = " ".join(f"{key}={value}" for key, value in detail.items())
    audit_logger.info("evento=%s usuario=%s %s", event, username or "-", extra)


class Authenticator:
    """Verifica credenciales contra ``users.yaml`` y lleva la cuenta de intentos fallidos."""

    def __init__(
        self,
        users: UsersConfig,
        max_failures: int,
        lockout_seconds: float,
        clock: Clock = time.time,
    ) -> None:
        self.users = users.users
        self.max_failures = max_failures
        self.lockout_seconds = lockout_seconds
        self.clock = clock
        self._failures: dict[str, int] = {}
        self._locked_until: dict[str, float] = {}
        # Hash con el que se compara un usuario inexistente: el tiempo de respuesta no revela
        # si el nombre existe.
        self._dummy_hash = next((u.password_hash for u in self.users.values()), None)

    def is_locked(self, username: str) -> bool:
        until = self._locked_until.get(username)
        if until is None:
            return False
        if self.clock() >= until:
            del self._locked_until[username]
            return False
        return True

    def authenticate(self, username: str, password: str) -> LoginResult:
        if self.is_locked(username):
            return LoginResult.LOCKED
        user = self.users.get(username)
        if user is not None:
            valid = verify_password(password, user.password_hash)
        else:
            if self._dummy_hash is not None:
                verify_password(password, self._dummy_hash)
            valid = False
        if valid:
            self._failures.pop(username, None)
            return LoginResult.OK
        failures = self._failures.get(username, 0) + 1
        if failures >= self.max_failures:
            self._failures.pop(username, None)
            self._locked_until[username] = self.clock() + self.lockout_seconds
            return LoginResult.LOCKED
        self._failures[username] = failures
        return LoginResult.INVALID

    def role_of(self, username: str) -> Role | None:
        user = self.users.get(username)
        return user.role if user is not None else None

    def known(self, username: str) -> str:
        """Nombre para la auditoría: solo si existe (un usuario puede escribir su contraseña en
        el campo de usuario por error, y no debe quedar en el registro)."""
        return username if username in self.users else "<desconocido>"


@dataclass
class PanelState:
    authenticator: Authenticator
    session_seconds: float
    clock: Clock


def state_of(request: Request) -> PanelState:
    return request.app.state.panel


def csrf_token(request: Request) -> str:
    """Token CSRF de la sesión; lo crea si todavía no existe."""
    token = request.session.get(SESSION_CSRF)
    if not token:
        token = secrets.token_urlsafe(32)
        request.session[SESSION_CSRF] = token
    return token


def start_session(request: Request, username: str) -> None:
    """Inicia la sesión desde cero (descarta lo anterior y renueva el token CSRF)."""
    request.session.clear()
    request.session[SESSION_USER] = username
    request.session[SESSION_SEEN] = state_of(request).clock()
    csrf_token(request)


def current_user(request: Request) -> CurrentUser:
    """Dependencia: usuario con sesión vigente, o ``LoginRequired``."""
    state = state_of(request)
    username = request.session.get(SESSION_USER)
    seen = request.session.get(SESSION_SEEN)
    if not username or not isinstance(seen, int | float):
        raise LoginRequired
    now = state.clock()
    if now - seen > state.session_seconds:
        request.session.clear()
        audit("sesion_expirada", username)
        raise LoginRequired
    role = state.authenticator.role_of(username)
    if role is None:
        # El usuario ya no existe en users.yaml.
        request.session.clear()
        raise LoginRequired
    request.session[SESSION_SEEN] = now
    return CurrentUser(username=username, role=role)


# Parámetro de ruta que exige sesión vigente: ``user: SessionUser``.
SessionUser = Annotated[CurrentUser, Depends(current_user)]


def require_role(*roles: Role) -> Callable[..., CurrentUser]:
    """Dependencia que exige uno de los roles; si no, responde 403."""
    allowed = frozenset(roles)

    def dependency(request: Request, user: SessionUser) -> CurrentUser:
        if user.role not in allowed:
            audit("acceso_denegado", user.username, rol=user.role, ruta=request.url.path)
            raise Forbidden
        return user

    return dependency


async def csrf_protect(request: Request) -> None:
    """Dependencia de los formularios POST: el token debe coincidir con el de la sesión."""
    form = await request.form()
    sent = form.get(CSRF_FIELD)
    expected = request.session.get(SESSION_CSRF)
    if not (isinstance(sent, str) and expected and secrets.compare_digest(sent, expected)):
        audit("csrf_invalido", request.session.get(SESSION_USER), ruta=request.url.path)
        raise Forbidden
