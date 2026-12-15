"""Vista de solicitudes de aprobación del panel (#51): lista de pendientes, detalle y decisión.

Solo el rol ``supervisor`` entra a estas rutas (amenaza PA-02) y todo ``POST`` lleva token CSRF
(PA-04). La decisión usa la misma lógica que el CLI (#41): ``Gateway.approve`` ejecuta la acción
y ``Gateway.reject`` la descarta, con el usuario **de la sesión** como quien decide (no un nombre
declarado, amenaza GW-10).

**Fricción deliberada:** el supervisor ve la acción, sus argumentos (enmascarados) y los
registros de Odoo, pero la justificación del agente queda oculta hasta que marca su propia
evaluación (de acuerdo, en desacuerdo o necesito revisar). La evaluación se guarda en la sesión,
y el servidor no acepta una decisión sin ella. Rechazar exige un comentario.
"""

import json
import re
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Protocol

from fastapi import APIRouter, Depends, Form, Request, Response
from fastapi.responses import RedirectResponse

from gateway.approvals import (
    PENDING,
    Approval,
    ApprovalError,
    ApprovalNotFound,
    ApprovalQueue,
    InvalidTransition,
)
from panel.auth import CurrentUser, audit, csrf_protect, require_role
from panel.rendering import render
from panel.users import Role

# Acciones de aprobación: solo supervisores (amenaza PA-02).
SupervisorUser = Annotated[CurrentUser, Depends(require_role(Role.SUPERVISOR))]

SESSION_EVALUATIONS = "evaluaciones"
MAX_COMMENT_LENGTH = 1000

# Argumentos que identifican un registro de Odoo: se enlazan aunque la solicitud no traiga
# ``odoo_refs`` (el gateway todavía no los completa al crear la solicitud).
REF_ARGUMENTS = {
    "factura_id": "account.move",
    "cliente_id": "res.partner",
    "oportunidad_id": "crm.lead",
}
ODOO_REF = re.compile(r"^(?P<model>[a-z_]+(?:\.[a-z_]+)+):(?P<id>[1-9]\d*)$")

UNAVAILABLE = "La cola de aprobaciones no está disponible: el gateway no está en ejecución."
NEEDS_EVALUATION = "Marca tu evaluación antes de decidir."
NEEDS_COMMENT = "Escribe un comentario con el motivo del rechazo."
COMMENT_TOO_LONG = f"El comentario no puede superar {MAX_COMMENT_LENGTH} caracteres."
INVALID_OPTION = "Opción no válida."


class ApprovalService(Protocol):
    """Lo que el panel necesita del gateway: la cola y la ejecución de las decisiones."""

    approvals: ApprovalQueue

    async def approve(self, approval_id: str, user: str, comment: str | None) -> Approval: ...

    async def reject(self, approval_id: str, user: str, comment: str | None) -> Approval: ...


ServiceProvider = Callable[[], ApprovalService]


class Evaluation(StrEnum):
    AGREE = "de_acuerdo"
    DISAGREE = "en_desacuerdo"
    REVIEW = "necesito_revisar"


EVALUATION_LABELS = {
    Evaluation.AGREE: "De acuerdo",
    Evaluation.DISAGREE: "En desacuerdo",
    Evaluation.REVIEW: "Necesito revisar",
}


class Choice(StrEnum):
    APPROVE = "aprobar"
    REJECT = "rechazar"


class Unavailable(Exception):
    """El gateway no publicó su cola (no arrancó o el panel se creó sin él)."""


router = APIRouter(prefix="/aprobaciones")


def service_of(request: Request) -> ApprovalService:
    provider: ServiceProvider | None = getattr(request.app.state, "approvals", None)
    if provider is None:
        raise Unavailable
    try:
        return provider()
    except KeyError as exc:  # el gateway todavía no terminó de arrancar
        raise Unavailable from exc


# --- Presentación ------------------------------------------------------------------------


def local_time(moment: datetime | None) -> str:
    return moment.astimezone().strftime("%Y-%m-%d %H:%M") if moment else "-"


def remaining(approval: Approval, now: datetime) -> str:
    """Tiempo que queda para decidir, como ``3 h 05 min``."""
    if approval.status != PENDING:
        return "-"
    minutes = int((approval.expires_at - now).total_seconds() // 60)
    if minutes <= 0:
        return "menos de 1 min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


def odoo_links(approval: Approval, base_url: str) -> list[tuple[str, str]]:
    """Registros de Odoo de la solicitud, como ``(referencia, url)``."""
    refs = list(approval.odoo_refs)
    for argument, model in REF_ARGUMENTS.items():
        value = approval.args_masked.get(argument)
        if isinstance(value, int) and not isinstance(value, bool):
            refs.append(f"{model}:{value}")
    links = []
    for ref in dict.fromkeys(refs):
        match = ODOO_REF.match(ref)
        if match:
            url = f"{base_url.rstrip('/')}/odoo/{match['model']}/{match['id']}"
            links.append((ref, url))
    return links


def pretty(value: Any) -> str:
    """JSON legible; un texto que es JSON (resultado de una herramienta) se expande."""
    if isinstance(value, list):
        return "\n".join(pretty(item) for item in value)
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    return json.dumps(value, ensure_ascii=False, indent=2)


def evaluations(request: Request) -> dict[str, str]:
    stored = request.session.get(SESSION_EVALUATIONS)
    return dict(stored) if isinstance(stored, dict) else {}


def show_detail(
    request: Request,
    user: CurrentUser,
    service: ApprovalService,
    approval: Approval,
    status_code: int = 200,
    error: str | None = None,
) -> Response:
    evaluation = evaluations(request).get(approval.id)
    result = approval.result
    if isinstance(result, dict) and "contenido" in result:
        result = result["contenido"]
    return render(
        request,
        "solicitud.html",
        status_code=status_code,
        user=user,
        approval=approval,
        pending=approval.status == PENDING,
        created=local_time(approval.created_at),
        expires=local_time(approval.expires_at),
        decided=local_time(approval.decided_at),
        remaining=remaining(approval, service.approvals.clock()),
        args=pretty(approval.args_masked),
        links=odoo_links(approval, request.app.state.odoo_url),
        result=pretty(result) if approval.result is not None else None,
        evaluation=EVALUATION_LABELS.get(evaluation) if evaluation else None,
        evaluation_options=EVALUATION_LABELS,
        error=error,
    )


def unavailable(request: Request, user: CurrentUser) -> Response:
    return render(request, "aprobaciones.html", status_code=503, user=user, error=UNAVAILABLE)


# --- Rutas -------------------------------------------------------------------------------


@router.get("", name="approvals")
async def list_pending(request: Request, user: SupervisorUser) -> Response:
    """Solicitudes pendientes, de la más antigua a la más nueva."""
    try:
        service = service_of(request)
    except Unavailable:
        return unavailable(request, user)
    now = service.approvals.clock()
    rows = [
        {
            "approval": approval,
            "created": local_time(approval.created_at),
            "remaining": remaining(approval, now),
        }
        for approval in service.approvals.list(PENDING)
    ]
    return render(request, "aprobaciones.html", user=user, rows=rows, error=None)


@router.get("/{approval_id}", name="approval_detail")
async def detail(request: Request, approval_id: str, user: SupervisorUser) -> Response:
    try:
        service = service_of(request)
        approval = service.approvals.get(approval_id)
    except Unavailable:
        return unavailable(request, user)
    except ApprovalNotFound as exc:
        return render(request, "aprobaciones.html", status_code=404, user=user, error=str(exc))
    return show_detail(request, user, service, approval)


@router.post(
    "/{approval_id}/evaluar", name="approval_evaluate", dependencies=[Depends(csrf_protect)]
)
async def evaluate(
    request: Request, approval_id: str, user: SupervisorUser, evaluacion: str = Form("")
) -> Response:
    """Guarda la evaluación propia del supervisor; recién entonces ve la justificación."""
    try:
        service = service_of(request)
        approval = service.approvals.get(approval_id)
    except Unavailable:
        return unavailable(request, user)
    except ApprovalNotFound:
        return RedirectResponse(request.url_for("approvals"), status_code=303)
    if evaluacion not in set(Evaluation):
        return show_detail(request, user, service, approval, 400, INVALID_OPTION)
    if approval.status == PENDING:
        stored = evaluations(request)
        stored[approval.id] = evaluacion
        request.session[SESSION_EVALUATIONS] = stored
        audit("evaluacion_solicitud", user.username, solicitud=approval.id, evaluacion=evaluacion)
    return RedirectResponse(
        request.url_for("approval_detail", approval_id=approval.id), status_code=303
    )


@router.post(
    "/{approval_id}/resolver", name="approval_resolve", dependencies=[Depends(csrf_protect)]
)
async def resolve(
    request: Request,
    approval_id: str,
    user: SupervisorUser,
    decision: str = Form(""),
    comentario: str = Form(""),
) -> Response:
    """Aprueba (y el gateway ejecuta) o rechaza la solicitud, en nombre del usuario de la
    sesión. La decisión queda en la auditoría con el usuario, la evaluación y el comentario."""
    try:
        service = service_of(request)
        approval = service.approvals.get(approval_id)
    except Unavailable:
        return unavailable(request, user)
    except ApprovalNotFound:
        return RedirectResponse(request.url_for("approvals"), status_code=303)

    comment = comentario.strip() or None
    evaluation = evaluations(request).get(approval.id)
    if decision not in set(Choice):
        return show_detail(request, user, service, approval, 400, INVALID_OPTION)
    if evaluation is None:
        return show_detail(request, user, service, approval, 409, NEEDS_EVALUATION)
    if decision == Choice.REJECT and comment is None:
        return show_detail(request, user, service, approval, 400, NEEDS_COMMENT)
    if comment is not None and len(comment) > MAX_COMMENT_LENGTH:
        return show_detail(request, user, service, approval, 400, COMMENT_TOO_LONG)

    action = service.approve if decision == Choice.APPROVE else service.reject
    detail = {
        "solicitud": approval.id,
        "decision": decision,
        "evaluacion": evaluation,
        # json.dumps: el comentario va entre comillas y sin saltos de línea en el log.
        "comentario": json.dumps(comment, ensure_ascii=False),
    }
    try:
        approval = await action(approval.id, user.username, comment)
    except InvalidTransition as exc:
        audit("decision_solicitud", user.username, **detail, resultado="estado_invalido")
        current = service.approvals.get(approval.id)
        return show_detail(request, user, service, current, 409, str(exc))
    except ApprovalError as exc:
        audit("decision_solicitud", user.username, **detail, resultado="rechazada")
        return show_detail(request, user, service, approval, 403, str(exc))

    audit("decision_solicitud", user.username, **detail, resultado=approval.status)
    stored = evaluations(request)
    stored.pop(approval.id, None)
    request.session[SESSION_EVALUATIONS] = stored
    return RedirectResponse(
        request.url_for("approval_detail", approval_id=approval.id), status_code=303
    )
