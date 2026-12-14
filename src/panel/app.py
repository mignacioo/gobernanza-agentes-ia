"""Panel web para supervisores y auditores, montado en el gateway bajo ``/panel`` (#50).

Esta es la base: inicio y cierre de sesión, roles y CSRF. Las vistas de solicitudes (#51) y de
traza (#52) se agregan como rutas protegidas con ``require_role(...)``.
"""

import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Form, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from panel.auth import (
    CSRF_FIELD,
    Authenticator,
    CurrentUser,
    Forbidden,
    LoginRequired,
    LoginResult,
    PanelState,
    SessionUser,
    audit,
    csrf_protect,
    csrf_token,
    current_user,
    require_role,
    start_session,
    state_of,
)
from panel.settings import PanelSettings
from panel.users import Role, load_users

logger = logging.getLogger(__name__)

PANEL_PREFIX = "/panel"
SESSION_COOKIE = "panel_session"
MIN_SECRET_LENGTH = 32
# Acciones de aprobación: solo supervisores (amenaza PA-02).
SupervisorUser = Annotated[CurrentUser, Depends(require_role(Role.SUPERVISOR))]
TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")

INVALID_LOGIN = "Usuario o contraseña incorrectos."
LOCKED_LOGIN = "Demasiados intentos fallidos. Espera unos minutos antes de volver a intentar."

# Cabeceras de seguridad para todas las respuestas del panel: sin caché de páginas con datos,
# sin incrustar el panel en otro sitio (clickjacking) y sin adivinar tipos de contenido.
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


def render(request: Request, name: str, status_code: int = 200, **context: object) -> Response:
    context.setdefault("csrf_field", CSRF_FIELD)
    context.setdefault("csrf_token", csrf_token(request))
    return TEMPLATES.TemplateResponse(request, name, context, status_code=status_code)


def create_panel(
    settings: PanelSettings,
    path: str = PANEL_PREFIX,
    clock: Callable[[], float] | None = None,
) -> FastAPI:
    """Crea la aplicación del panel. Falla si falta la clave o ``users.yaml`` es inválido."""
    secret = settings.secret_key.get_secret_value()
    if len(secret) < MIN_SECRET_LENGTH:
        raise ValueError(f"PANEL_SECRET_KEY debe tener al menos {MIN_SECRET_LENGTH} caracteres")
    users = load_users(settings.users_path)
    authenticator = Authenticator(
        users,
        max_failures=settings.max_failed_logins,
        lockout_seconds=settings.lockout_minutes * 60,
        clock=clock or time.time,
    )

    app = FastAPI(title="Panel de gobernanza", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.panel = PanelState(
        authenticator=authenticator,
        session_seconds=settings.session_minutes * 60,
        clock=authenticator.clock,
    )
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        session_cookie=SESSION_COOKIE,
        max_age=settings.session_minutes * 60,
        path=path,
        same_site="strict",
        # El panel solo escucha en 127.0.0.1 por HTTP; con HTTPS habría que activarlo.
        https_only=False,
    )

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    @app.exception_handler(LoginRequired)
    async def to_login(request: Request, exc: LoginRequired) -> Response:
        return RedirectResponse(request.url_for("login_form"), status_code=303)

    @app.exception_handler(Forbidden)
    async def forbidden(request: Request, exc: Forbidden) -> Response:
        return render(request, "error.html", status_code=403, user=None)

    @app.get("/", name="home")
    async def home(request: Request, user: SessionUser) -> Response:
        return render(request, "inicio.html", user=user, Role=Role)

    @app.get("/login", name="login_form")
    async def login_form(request: Request) -> Response:
        try:
            current_user(request)
        except LoginRequired:
            return render(request, "login.html", user=None, error=None)
        return RedirectResponse(request.url_for("home"), status_code=303)

    @app.post("/login", name="login", dependencies=[Depends(csrf_protect)])
    async def login(
        request: Request, username: str = Form(""), password: str = Form("")
    ) -> Response:
        authenticator = state_of(request).authenticator
        username = username.strip().lower()
        result = authenticator.authenticate(username, password)
        if result is LoginResult.OK:
            start_session(request, username)
            audit("inicio_sesion", username, resultado="exito", rol=authenticator.role_of(username))
            return RedirectResponse(request.url_for("home"), status_code=303)
        name = authenticator.known(username)
        if result is LoginResult.LOCKED:
            audit("inicio_sesion", name, resultado="bloqueado")
            return render(request, "login.html", status_code=429, user=None, error=LOCKED_LOGIN)
        audit("inicio_sesion", name, resultado="fallido")
        return render(request, "login.html", status_code=401, user=None, error=INVALID_LOGIN)

    @app.post("/logout", name="logout", dependencies=[Depends(csrf_protect)])
    async def logout(request: Request, user: SessionUser) -> Response:
        audit("cierre_sesion", user.username)
        request.session.clear()
        return RedirectResponse(request.url_for("login_form"), status_code=303)

    # La vista y la resolución de solicitudes llegan en #51.
    @app.get("/aprobaciones", name="approvals")
    async def approvals(request: Request, user: SupervisorUser) -> Response:
        return render(request, "aprobaciones.html", user=user)

    return app


def mount_panel(
    app: FastAPI, settings: PanelSettings | None = None, path: str = PANEL_PREFIX
) -> bool:
    """Monta el panel en ``app`` bajo ``path``. Sin ``PANEL_SECRET_KEY`` no se monta."""
    settings = settings or PanelSettings()
    if not settings.secret_key.get_secret_value():
        logger.warning("PANEL_SECRET_KEY no está definida: el panel web no se monta")
        return False
    app.mount(path, create_panel(settings, path=path))
    return True
