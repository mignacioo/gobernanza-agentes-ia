"""Vista de la traza de auditoría del panel (#52): consulta, exportación a CSV y verificación.

Solo los roles ``auditor`` y ``admin`` entran a estas rutas (RS-AUT-01, amenaza GW-11): el
supervisor decide las solicitudes, pero no consulta la evidencia. Todo se lee de la traza del
gateway en ejecución, sin modificarla:

- la consulta reutiliza ``AuditLog.query`` y ``AuditFilter`` (#48), los mismos de
  ``GET /api/audit`` y del CLI ``list``, con los mismos filtros (fecha, agente, herramienta y
  decisión) y la misma vista de cada entrada (``entry_view``);
- la verificación reutiliza ``verify_chain`` (#49), la misma del CLI ``verify``, con ancla
  opcional;
- la exportación entrega en CSV todas las entradas que cumplen el filtro.

Las entradas se muestran tal como están guardadas: los datos sensibles ya son tokens (#46,
RS-AUD-02) y nada se desenmascara. Las plantillas escapan el HTML (amenaza PA-05) y el CSV
neutraliza las fórmulas de hoja de cálculo.
"""

import argparse
import csv
import io
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request, Response

from gateway.audit import (
    DECISIONS,
    MAX_LIMIT,
    AuditFilter,
    AuditLog,
    AuditPage,
    VerificationResult,
    canonical_json,
    entry_view,
    parse_anchor,
    verify_chain,
)
from panel.auth import CurrentUser, audit, csrf_protect, require_role
from panel.rendering import render
from panel.users import Role

# Consulta de la traza: auditores y administradores (RS-AUT-01).
AuditorUser = Annotated[CurrentUser, Depends(require_role(Role.AUDITOR, Role.ADMIN))]

AuditProvider = Callable[[], AuditLog]

PAGE_SIZE = 50
# Tope de la página pedida: un número enorme desbordaría el OFFSET de SQLite (error 500).
MAX_PAGE = 1_000_000
# Parámetros de la consulta (los mismos nombres que ``GET /api/audit``).
FILTER_FIELDS = ("desde", "hasta", "agente", "herramienta", "decision")
CSV_COLUMNS = (
    "seq",
    "fecha",
    "agente",
    "herramienta",
    "riesgo",
    "decision",
    "motivo",
    "aprobador",
    "solicitud_id",
    "argumentos",
    "registros_odoo",
    "hash_anterior",
    "hash",
)
# Una celda que empieza con estos caracteres se interpreta como fórmula en una hoja de cálculo.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

UNAVAILABLE = "La traza no está disponible: el gateway no está en ejecución."


class Unavailable(Exception):
    """El gateway no publicó su traza (no arrancó o el panel se creó sin ella)."""


router = APIRouter(prefix="/traza")


def audit_log_of(request: Request) -> AuditLog:
    provider: AuditProvider | None = getattr(request.app.state, "audit", None)
    if provider is None:
        raise Unavailable
    try:
        return provider()
    except KeyError as exc:  # el gateway todavía no terminó de arrancar
        raise Unavailable from exc


# --- Filtros y presentación --------------------------------------------------------------


def filter_values(request: Request) -> dict[str, str]:
    """Los filtros de la URL, sin espacios sobrantes; los vacíos no se incluyen."""
    values = {name: request.query_params.get(name, "").strip() for name in FILTER_FIELDS}
    return {name: value for name, value in values.items() if value}


def page_number(request: Request) -> int:
    text = request.query_params.get("pagina", "1")
    if not text.isdigit() or len(text) > len(str(MAX_PAGE)):
        return 1
    return min(max(int(text), 1), MAX_PAGE)


def build_filter(values: dict[str, str]) -> AuditFilter:
    """``AuditFilter`` de la consulta; ``ValueError`` si una fecha o la decisión no valen."""
    return AuditFilter.from_text(*(values.get(name) for name in FILTER_FIELDS))


def utc_time(moment: datetime) -> str:
    """Fecha en UTC, como la interpretan los filtros ``desde``/``hasta`` y el CLI ``list``."""
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def url_with(request: Request, name: str, values: dict[str, str], **extra: object) -> str:
    query = urlencode(values | {key: str(value) for key, value in extra.items()})
    url = str(request.url_for(name))
    return f"{url}?{query}" if query else url


def rows_of(page: AuditPage) -> list[dict[str, Any]]:
    rows = []
    for entry in page.entries:
        view = entry_view(entry)
        view["fecha"] = utc_time(entry.ts)
        view["argumentos"] = canonical_json(entry.args_masked)
        rows.append(view)
    return rows


def show(
    request: Request,
    user: CurrentUser,
    status_code: int = 200,
    error: str | None = None,
    verification: VerificationResult | None = None,
    anchor: str = "",
) -> Response:
    """Página de la traza con los filtros de la URL, y el resultado de la verificación."""
    values = filter_values(request)
    number = page_number(request)
    context: dict[str, Any] = {
        "user": user,
        "values": values,
        "decisions": DECISIONS,
        "error": error,
        "verification": verification,
        "anchor": anchor,
        "rows": [],
        "total": 0,
        "page": number,
        "pages": 0,
        "prev_url": None,
        "next_url": None,
        "csv_url": url_with(request, "audit_csv", values),
        "verify_url": url_with(request, "audit_verify", values, pagina=number),
    }
    try:
        audit_log = audit_log_of(request)
    except Unavailable:
        return render(request, "traza.html", status_code=503, **context | {"error": UNAVAILABLE})
    try:
        filters = build_filter(values)
    except ValueError as exc:
        return render(request, "traza.html", status_code=400, **context | {"error": str(exc)})
    page = audit_log.query(filters, limit=PAGE_SIZE, offset=(number - 1) * PAGE_SIZE)
    pages = (page.total + PAGE_SIZE - 1) // PAGE_SIZE
    if number > 1:
        context["prev_url"] = url_with(request, "audit", values, pagina=number - 1)
    if number < pages:
        context["next_url"] = url_with(request, "audit", values, pagina=number + 1)
    context |= {"rows": rows_of(page), "total": page.total, "pages": pages}
    return render(request, "traza.html", status_code=status_code, **context)


def all_entries(audit_log: AuditLog, filters: AuditFilter) -> Iterator[dict[str, Any]]:
    """Todas las entradas que cumplen el filtro, por páginas de ``MAX_LIMIT``.

    Una entrada nueva desplaza las demás hacia páginas posteriores (el orden es de la más
    reciente a la más antigua): no se pierde ninguna, y las repetidas se descartan por ``seq``.
    """
    seen: set[int] = set()
    offset = 0
    while True:
        page = audit_log.query(filters, limit=MAX_LIMIT, offset=offset)
        for entry in page.entries:
            if entry.seq not in seen:
                seen.add(entry.seq)
                yield entry_view(entry)
        offset += MAX_LIMIT
        if offset >= page.total or not page.entries:
            return


def csv_cell(value: Any) -> str:
    """Texto de una celda: JSON para listas y diccionarios, y sin fórmulas ejecutables."""
    if value is None:
        return ""
    text = canonical_json(value) if isinstance(value, dict | list) else str(value)
    return f"'{text}" if text.startswith(FORMULA_PREFIXES) else text


def to_csv(views: Iterator[dict[str, Any]]) -> tuple[str, int]:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_COLUMNS)
    count = 0
    for view in views:
        writer.writerow([csv_cell(view[column]) for column in CSV_COLUMNS])
        count += 1
    return buffer.getvalue(), count


# --- Rutas -------------------------------------------------------------------------------


@router.get("", name="audit")
async def list_entries(request: Request, user: AuditorUser) -> Response:
    """Entradas de la traza que cumplen los filtros, de la más reciente a la más antigua."""
    return show(request, user)


@router.get("/csv", name="audit_csv")
async def export_csv(request: Request, user: AuditorUser) -> Response:
    """Todas las entradas que cumplen los filtros, como archivo CSV."""
    values = filter_values(request)
    try:
        audit_log = audit_log_of(request)
        filters = build_filter(values)
    except (Unavailable, ValueError):
        return show(request, user)  # la página explica el error con su código (503 o 400)
    content, count = to_csv(all_entries(audit_log, filters))
    audit("exportacion_traza", user.username, entradas=count, filtros=canonical_json(values))
    # BOM UTF-8: las hojas de cálculo reconocen así los acentos.
    return Response(
        "﻿" + content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="traza.csv"'},
    )


@router.post("/verificar", name="audit_verify", dependencies=[Depends(csrf_protect)])
async def verify(request: Request, user: AuditorUser, ancla: str = Form("")) -> Response:
    """Recalcula la cadena (#49) y muestra si está íntegra o desde qué entrada se rompe."""
    anchor_text = ancla.strip()
    try:
        audit_log = audit_log_of(request)
    except Unavailable:
        return show(request, user)
    try:
        anchor = parse_anchor(anchor_text) if anchor_text else None
    except argparse.ArgumentTypeError as exc:
        return show(request, user, 400, error=str(exc).capitalize() + ".", anchor=anchor_text)
    result = verify_chain(audit_log.conn, anchor)
    audit(
        "verificacion_traza",
        user.username,
        resultado="integra" if result.ok else "alterada",
        entradas=result.checked,
        primera_alterada=result.first_broken_seq or "-",
        ancla="si" if anchor else "no",
    )
    return show(request, user, verification=result, anchor=anchor_text)
