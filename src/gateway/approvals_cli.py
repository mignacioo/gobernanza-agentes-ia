"""CLI de aprobación para supervisores (#41), mientras no exista el panel web (Sprint 5).

Uso: ``uv run python -m gateway.approvals <comando>``::

    list [--estado pendiente|aprobada|rechazada|expirada|ejecutada|fallida|todas]
    show <id>
    approve <id> --user NOMBRE [--comment TEXTO] [--yes]
    reject <id> --user NOMBRE [--comment TEXTO] [--yes]

``list`` y ``show`` leen la cola en ``data/gateway.db``. ``approve`` y ``reject`` muestran la
solicitud completa, piden confirmación y deciden **a través del gateway en ejecución**
(``POST /api/approvals/<id>/approve``): así la acción la ejecuta el gateway y nunca este CLI
directamente contra Odoo. El id se puede abreviar con sus primeros caracteres.
"""

import argparse
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import httpx

from gateway.approvals import PENDING, Approval, ApprovalNotFound, ApprovalQueue
from gateway.db import APPROVAL_STATUSES, connect
from gateway.settings import GatewaySettings

ALL = "todas"
SHORT_ID = 8
COLUMN_WIDTH = 40

Read = Callable[[str], str]
Write = Callable[[str], None]


class CliError(Exception):
    """Error que se muestra al supervisor tal cual, sin traza."""


# --- Formato -----------------------------------------------------------------------------


def _time(moment: datetime | None) -> str:
    return moment.astimezone().strftime("%Y-%m-%d %H:%M") if moment else "-"


def _cut(text: str, width: int = COLUMN_WIDTH) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 1] + "…"


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))


def format_table(approvals: list[Approval]) -> str:
    """Tabla de solicitudes: lo necesario para elegir cuál revisar."""
    header = ("ID", "CREADA", "AGENTE", "HERRAMIENTA", "RIESGO", "ESTADO", "JUSTIFICACIÓN", "ARGS")
    rows = [
        (
            a.id[:SHORT_ID],
            _time(a.created_at),
            a.agent_id,
            a.tool,
            str(a.risk),
            a.status,
            _cut(a.justification or "-"),
            _cut(_compact(a.args_masked)),
        )
        for a in approvals
    ]
    widths = [max(len(row[i]) for row in [header, *rows]) for i in range(len(header))]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in [header, *rows]
    )


def _pretty(value: Any) -> str:
    """JSON legible. Un texto que es JSON (como el resultado de una herramienta) se expande."""
    if isinstance(value, list):
        return "\n".join(_pretty(item) for item in value)
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    return json.dumps(value, ensure_ascii=False, indent=2)


def _indent(text: str) -> str:
    return "\n".join("  " + line for line in text.splitlines())


def format_detail(approval: Approval) -> str:
    """Contexto completo de una solicitud: lo que el supervisor revisa antes de decidir."""
    lines = [
        f"Solicitud      {approval.id}",
        f"Estado         {approval.status}",
        f"Agente         {approval.agent_id}",
        f"Herramienta    {approval.tool}",
        f"Riesgo         {approval.risk}",
        f"Creada         {_time(approval.created_at)}",
        f"Expira         {_time(approval.expires_at)}",
        f"Justificación  {approval.justification or '-'}",
        "Argumentos",
        _indent(_pretty(approval.args_masked)),
    ]
    if approval.odoo_refs:
        lines.append(f"Registros      {', '.join(approval.odoo_refs)}")
    if approval.decided_by or approval.decided_at:
        lines.append(f"Decidida por   {approval.decided_by or '- (expiró)'}")
        lines.append(f"Decidida el    {_time(approval.decided_at)}")
        lines.append(f"Comentario     {approval.decision_comment or '-'}")
    if approval.result is not None:
        content = approval.result
        if isinstance(content, dict) and "contenido" in content:
            content = content["contenido"]
        lines += ["Resultado", _indent(_pretty(content))]
    return "\n".join(lines)


# --- Cola y gateway ----------------------------------------------------------------------


def resolve(queue: ApprovalQueue, approval_id: str) -> Approval:
    """La solicitud con ese id o con ese prefijo (si es único)."""
    try:
        return queue.get(approval_id)
    except ApprovalNotFound:
        pass
    matches = [a for a in queue.list() if a.id.startswith(approval_id)] if approval_id else []
    if not matches:
        raise CliError(f"No existe una solicitud con id {approval_id}.")
    if len(matches) > 1:
        raise CliError(f"El id {approval_id} es ambiguo: escribe más caracteres.")
    return matches[0]


def gateway_url(settings: GatewaySettings) -> str:
    host = f"[{settings.host}]" if ":" in settings.host else settings.host
    return f"http://{host}:{settings.port}"


def decide(
    base_url: str,
    action: str,
    approval_id: str,
    user: str,
    comment: str | None,
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Envía la decisión al gateway en ejecución y devuelve la solicitud actualizada."""
    http = client or httpx.Client(base_url=base_url, timeout=120)
    try:
        response = http.post(
            f"/api/approvals/{approval_id}/{action}", json={"user": user, "comment": comment}
        )
    except httpx.TransportError as exc:
        raise CliError(
            f"El gateway no responde en {base_url}: inícialo con `uv run python -m gateway`. "
            "Las decisiones se aplican a través de él; no se cambió nada."
        ) from exc
    finally:
        if client is None:
            http.close()
    if response.status_code >= 400:
        detail = response.json().get("detail") if response.content else None
        if not isinstance(detail, str):
            detail = f"el gateway respondió {response.status_code}"
        raise CliError(detail)
    return response.json()


# --- Comandos ----------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m gateway.approvals",
        description="Revisa y resuelve las solicitudes de aprobación del gateway.",
    )
    parser.add_argument("--gateway-url", help="URL del gateway (por defecto, la de GATEWAY_*).")
    commands = parser.add_subparsers(dest="command", required=True, metavar="comando")

    listing = commands.add_parser("list", help="Lista las solicitudes (por defecto, pendientes).")
    listing.add_argument(
        "--estado", choices=[*APPROVAL_STATUSES, ALL], default=PENDING, help="Filtra por estado."
    )

    show = commands.add_parser("show", help="Muestra una solicitud con todo su contexto.")
    show.add_argument("id")

    for name, help_text in (
        ("approve", "Aprueba una solicitud: el gateway ejecuta la acción."),
        ("reject", "Rechaza una solicitud: la acción no se ejecuta."),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("id")
        command.add_argument("--user", required=True, help="Nombre de quien decide.")
        command.add_argument("--comment", help="Motivo de la decisión.")
        command.add_argument("--yes", action="store_true", help="No pedir confirmación.")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    settings: GatewaySettings | None = None,
    read: Read = input,
    write: Write = print,
    client: httpx.Client | None = None,
) -> int:
    """Ejecuta un comando. Devuelve 0 si salió bien y 1 si hubo un error."""
    args = build_parser().parse_args(argv)
    settings = settings or GatewaySettings()
    conn = connect(settings.db_path)
    queue = ApprovalQueue(conn, ttl=timedelta(hours=settings.approval_ttl_hours))
    try:
        if args.command == "list":
            approvals = queue.list(None if args.estado == ALL else args.estado)
            if not approvals:
                label = "" if args.estado == ALL else f" {args.estado}s"
                write(f"No hay solicitudes{label}.")
            else:
                write(format_table(approvals))
            return 0

        approval = resolve(queue, args.id)
        if args.command == "show":
            write(format_detail(approval))
            return 0

        write(format_detail(approval))
        if approval.status != PENDING:
            verb = "aprobar" if args.command == "approve" else "rechazar"
            raise CliError(f"La solicitud está {approval.status}; no se puede {verb}.")
        question = (
            "¿Aprobar y ejecutar esta acción? [s/N] "
            if args.command == "approve"
            else "¿Rechazar esta solicitud? [s/N] "
        )
        if not args.yes and read(question).strip().lower() not in {"s", "si", "sí"}:
            write("Cancelado: no se cambió nada.")
            return 0

        url = args.gateway_url or gateway_url(settings)
        result = decide(url, args.command, approval.id, args.user, args.comment, client=client)
        write("")
        write(f"Solicitud {result['estado']}.")
        if result.get("resultado") is not None:
            write(_pretty(result["resultado"].get("contenido", result["resultado"])))
        return 1 if result["estado"] == "fallida" else 0
    except CliError as exc:
        write(f"error: {exc}")
        return 1
    finally:
        conn.close()
