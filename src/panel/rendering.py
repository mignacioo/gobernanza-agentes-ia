"""Plantillas Jinja2 del panel (escape automático de HTML, amenaza PA-05)."""

from pathlib import Path

from fastapi import Request, Response
from fastapi.templating import Jinja2Templates

from panel.auth import CSRF_FIELD, csrf_token

TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")


def render(request: Request, name: str, status_code: int = 200, **context: object) -> Response:
    """Página del panel; toda plantilla recibe el token CSRF para sus formularios."""
    context.setdefault("csrf_field", CSRF_FIELD)
    context.setdefault("csrf_token", csrf_token(request))
    return TEMPLATES.TemplateResponse(request, name, context, status_code=status_code)
