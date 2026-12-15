"""CLI de consulta de la traza para auditores (#48), mientras no exista la vista del panel (#52).

Uso: ``uv run python -m gateway.audit list [filtros]``::

    list [--desde FECHA] [--hasta FECHA] [--agente ID] [--herramienta NOMBRE]
         [--decision permitida|bloqueada|...] [--limite N] [--offset N] [--json]

Las fechas son ``AAAA-MM-DD`` o fecha y hora ISO 8601 en UTC; ``--hasta`` incluye lo indicado.
Lee la traza de ``data/gateway.db`` (``GATEWAY_DB_PATH``) sin modificarla, así que
funciona con o sin el gateway en ejecución. Muestra las entradas de la más reciente a la más
antigua, con los valores tal como están guardados: sin datos sensibles en claro (RS-AUD-02).
"""

import argparse
import json
from collections.abc import Callable
from typing import Any

from gateway.audit import (
    DECISIONS,
    DEFAULT_LIMIT,
    MAX_LIMIT,
    AuditEntry,
    AuditFilter,
    AuditLog,
    AuditPage,
    page_view,
)
from gateway.db import connect
from gateway.settings import GatewaySettings

COLUMN_WIDTH = 40

Write = Callable[[str], None]


def _cut(text: str, width: int = COLUMN_WIDTH) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 1] + "…"


def format_table(entries: list[AuditEntry]) -> str:
    """Tabla de entradas: fecha, agente, herramienta, registros de Odoo, decisión y aprobador."""
    header = (
        "SEQ",
        "FECHA (UTC)",
        "AGENTE",
        "HERRAMIENTA",
        "RIESGO",
        "DECISIÓN",
        "APROBADOR",
        "REGISTROS ODOO",
        "MOTIVO",
    )
    rows = [
        (
            str(entry.seq),
            entry.ts.strftime("%Y-%m-%d %H:%M:%S"),
            entry.agent_id,
            entry.tool,
            str(entry.risk),
            entry.decision,
            entry.approver or "-",
            _cut(", ".join(entry.odoo_refs) or "-"),
            _cut(entry.reason or "-"),
        )
        for entry in entries
    ]
    widths = [max(len(row[i]) for row in [header, *rows]) for i in range(len(header))]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in [header, *rows]
    )


def summary(page: AuditPage) -> str:
    """Qué parte del total se muestra y cómo ver la siguiente página."""
    first, last = page.offset + 1, page.offset + len(page.entries)
    text = f"Entradas {first}–{last} de {page.total}, de la más reciente a la más antigua."
    if last < page.total:
        text += f" Siguiente página: --offset {last}."
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m gateway.audit",
        description="Consulta la traza de auditoría del gateway (solo lectura).",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="comando")
    listing = commands.add_parser("list", help="Lista las entradas que cumplen los filtros.")
    listing.add_argument("--desde", help="Desde esta fecha (AAAA-MM-DD o ISO 8601, UTC).")
    listing.add_argument("--hasta", help="Hasta esta fecha, inclusive.")
    listing.add_argument("--agente", help="Id del agente.")
    listing.add_argument("--herramienta", help="Nombre de la herramienta (crm.buscar_clientes).")
    listing.add_argument("--decision", choices=DECISIONS, help="Decisión del gateway.")
    listing.add_argument(
        "--limite",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"Entradas por página (1 a {MAX_LIMIT}; por defecto {DEFAULT_LIMIT}).",
    )
    listing.add_argument("--offset", type=int, default=0, help="Entradas a saltar.")
    listing.add_argument("--json", action="store_true", help="Salida en JSON, como la API.")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    settings: GatewaySettings | None = None,
    write: Write = print,
) -> int:
    """Ejecuta un comando. Devuelve 0 si salió bien y 1 si hubo un error."""
    args = build_parser().parse_args(argv)
    settings = settings or GatewaySettings()
    conn = connect(settings.db_path)
    try:
        filters = AuditFilter.from_text(
            args.desde, args.hasta, args.agente, args.herramienta, args.decision
        )
        page = AuditLog(conn).query(filters, limit=args.limite, offset=args.offset)
    except ValueError as exc:
        write(f"error: {exc}")
        return 1
    finally:
        conn.close()

    if args.json:
        write(json.dumps(page_view(page), ensure_ascii=False, indent=2))
    elif not page.entries:
        write(_empty_message(args, page))
    else:
        write(format_table(page.entries))
        write("")
        write(summary(page))
    return 0


def _empty_message(args: Any, page: AuditPage) -> str:
    filtered = any((args.desde, args.hasta, args.agente, args.herramienta, args.decision))
    if page.total and page.offset >= page.total:
        return f"No hay más entradas: el filtro tiene {page.total}."
    if filtered:
        return "No hay entradas que cumplan el filtro."
    return "No hay entradas en la traza."
