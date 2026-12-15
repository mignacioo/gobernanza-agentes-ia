"""CLI de la traza para auditores: consulta (#48) y verificación de integridad (#49).

Uso: ``uv run python -m gateway.audit <comando>``::

    list   [--db RUTA] [--desde FECHA] [--hasta FECHA] [--agente ID] [--herramienta NOMBRE]
           [--decision permitida|bloqueada|...] [--limite N] [--offset N] [--json]
    verify [--db RUTA] [--ancla SEQ:HASH]

Los dos comandos abren la base solo para lectura y no la crean si no existe: con una ruta
equivocada responden con un error (código 2), no con una traza vacía.

Las fechas son ``AAAA-MM-DD`` o fecha y hora ISO 8601 en UTC; ``--hasta`` incluye lo indicado.
Lee la traza de ``data/gateway.db`` (``GATEWAY_DB_PATH``) sin modificarla, así que
funciona con o sin el gateway en ejecución. Muestra las entradas de la más reciente a la más
antigua, con los valores tal como están guardados: sin datos sensibles en claro (RS-AUD-02).
"""

import argparse
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from gateway.audit import (
    DECISIONS,
    DEFAULT_LIMIT,
    MAX_LIMIT,
    AuditEntry,
    AuditFilter,
    AuditLog,
    AuditPage,
    open_read_only,
    page_view,
    parse_anchor,
    verify_chain,
)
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
        description="Consulta y verifica la traza de auditoría del gateway (solo lectura).",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="comando")
    db_help = "Base SQLite (por omisión, GATEWAY_DB_PATH o data/gateway.db)."
    listing = commands.add_parser("list", help="Lista las entradas que cumplen los filtros.")
    listing.add_argument("--db", type=Path, help=db_help)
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
    verify = commands.add_parser("verify", help="Verifica la integridad de la cadena de hashes.")
    verify.add_argument("--db", type=Path, help=db_help)
    verify.add_argument(
        "--ancla",
        type=parse_anchor,
        metavar="SEQ:HASH",
        help="Entrada y hash anotados en una verificación anterior.",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    settings: GatewaySettings | None = None,
    write: Write = print,
) -> int:
    """Ejecuta un comando.

    ``list`` devuelve 0 si salió bien y 1 si un filtro es inválido. ``verify`` devuelve 0 si
    la traza está íntegra y 1 si fue alterada. Los dos devuelven 2 si no pudieron abrir la base.
    """
    args = build_parser().parse_args(argv)
    db_path = args.db or (settings or GatewaySettings()).db_path
    try:
        conn = open_read_only(db_path)
    except (FileNotFoundError, sqlite3.Error) as exc:
        write(f"Error: {exc}.")
        return 2
    try:
        if args.command == "verify":
            return _verify(conn, args.ancla, write)
        filters = AuditFilter.from_text(
            args.desde, args.hasta, args.agente, args.herramienta, args.decision
        )
        page = AuditLog(conn, read_only=True).query(filters, limit=args.limite, offset=args.offset)
    except ValueError as exc:
        write(f"error: {exc}")
        return 1
    except sqlite3.Error as exc:  # por ejemplo, una base sin la tabla audit_log
        write(f"Error: no se pudo leer la traza: {exc}.")
        return 2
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


def _verify(conn: sqlite3.Connection, anchor: tuple[int, str] | None, write: Write) -> int:
    """``verify``: 0 si la traza está íntegra y 1 si fue alterada (#49)."""
    result = verify_chain(conn, anchor)
    if result.ok:
        write(result.detail)
        if result.last_hash is not None:
            write(f"Ancla para la próxima verificación: {result.checked}:{result.last_hash}")
        return 0
    where = (
        f" desde la entrada {result.first_broken_seq}"
        if result.first_broken_seq is not None
        else ""
    )
    write(f"TRAZA ALTERADA{where}. {result.detail}")
    write(f"Entradas confirmadas antes del corte: {result.checked}.")
    return 1


def _empty_message(args: Any, page: AuditPage) -> str:
    filtered = any((args.desde, args.hasta, args.agente, args.herramienta, args.decision))
    if page.total and page.offset >= page.total:
        return f"No hay más entradas: el filtro tiene {page.total}."
    if filtered:
        return "No hay entradas que cumplan el filtro."
    return "No hay entradas en la traza."
