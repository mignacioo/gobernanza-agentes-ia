"""Mide los indicadores del prototipo tras un recorrido de la demo (#56, ``docs/pruebas.md`` §6).

Fuentes, todas locales:

- la traza ``audit_log`` de ``data/gateway.db`` (#47), abierta en solo lectura;
- lo enviado al modelo, ``logs/llm_outbound.jsonl`` (RS-DAT-02), del que salen las
  invocaciones que pidió el modelo y los datos en claro (con ``verificar_fugas.py``, #46);
- las políticas de ``config/policies.yaml``.

Indicadores del recorrido (siempre):

- **Acciones evaluadas y registradas**: cada invocación que pidió el modelo tiene su decisión
  en la traza (``permitida``, ``bloqueada``, ``pendiente`` o ``fallida``). Meta: 100 %.
- **Solicitudes de aprobación cerradas en la traza**: cada ``aprobada`` tiene su ``ejecutada``
  o ``fallida``. Meta: 100 %.
- **Acciones no autorizadas bloqueadas o pendientes**: ninguna acción sin política ni de riesgo
  alto quedó ``permitida``, y ninguna ``ejecutada`` carece de aprobación previa. Meta: 100 %.
- **Datos personales en claro enviados al modelo** (``verificar_fugas.py``). Meta: 0.
- **Integridad de la traza** (``verify_chain``, #49). Meta: íntegra.
- **Alteraciones detectadas**: sobre una copia temporal de la base (sin los *triggers*), se
  modifica cada entrada por separado y se comprueba que la verificación indica esa entrada.
  Meta: 100 %. La base original no se toca.

Indicadores de rendimiento (opcionales):

- ``--rendimiento``: **tiempo agregado por el gateway** (políticas, enmascaramiento, validación
  y auditoría) por acción. Se invoca ``Gateway.handle_call`` con un servidor que responde al
  instante, así que todo el tiempo medido es el que agrega el gateway. Usa una base y una
  clave de bóveda temporales. Meta: ≤ 1 s por acción (RNF06).
- ``--habilitar HERRAMIENTA``: **tiempo para habilitar una herramienta** sin cambiar código. En
  una copia temporal de la configuración se quita la herramienta de ``mcp_servers.yaml``, se
  arranca y se comprueba que no se publica; luego se vuelve a declarar (una línea de YAML) y se
  mide el reinicio hasta que el agente la ve. Lanza los servidores MCP reales (necesita la
  ``.env`` con la conexión a Odoo).

Uso, desde la raíz del repositorio::

    uv run python scripts/medir_indicadores.py
    uv run python scripts/medir_indicadores.py --desde 2026-12-14T15:00 --rendimiento \\
        --habilitar crm.crear_oportunidad

Termina con 0 si todos los indicadores cumplen su meta, 1 si alguno no la cumple y 2 si no
puede leer las fuentes o no hay acciones que medir. No imprime argumentos ni datos de la
traza: solo conteos, tiempos y nombres de herramientas.
"""

import argparse
import asyncio
import importlib.util
import json
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import mcp_types as types
from cryptography.fernet import Fernet
from pydantic import SecretStr

from common.config import ConfigError, load_mcp_servers_config
from gateway.app import Gateway
from gateway.approvals import ApprovalQueue
from gateway.audit import AuditEntry, AuditLog, open_read_only, parse_moment, verify_chain
from gateway.db import connect
from gateway.downstream import Downstream, ToolRoute
from gateway.masking.detectors import SensitiveDataDetector, load_masking_config
from gateway.masking.vault import TokenVault
from gateway.policy import PolicyEngine, Risk, load_policies

DEFAULT_DB = Path("data/gateway.db")
DEFAULT_LOG = Path("logs/llm_outbound.jsonl")
DEFAULT_MCP_SERVERS = Path("config/mcp_servers.yaml")
DEFAULT_POLICIES = Path("config/policies.yaml")

# Decisiones con que el gateway responde a una invocación del agente. Las demás (``aprobada``,
# ``rechazada``, ``ejecutada`` y la ``fallida`` tras aprobar) son pasos de una solicitud.
FIRST_DECISIONS = ("permitida", "bloqueada", "pendiente", "fallida")
# Herramienta propia del gateway: no está en las políticas y siempre se permite (riesgo bajo).
GATEWAY_TOOLS = frozenset({"gobernanza.consultar_solicitud"})
LATENCY_TARGET_MS = 1000.0


@dataclass(frozen=True)
class Indicator:
    """Un indicador medido: nombre, meta, valor obtenido y si cumple la meta."""

    name: str
    target: str
    value: str
    ok: bool


# --- Lo que pidió el modelo (llm_outbound.jsonl) --------------------------------------------


def _requests(log: Path, since: datetime | None) -> Iterator[dict[str, Any]]:
    for _, entry in _numbered_requests(log, since):
        yield entry


def _numbered_requests(log: Path, since: datetime | None) -> Iterator[tuple[int, dict[str, Any]]]:
    """Solicitudes al modelo desde ``since``, con su número de línea en el registro."""
    with log.open(encoding="utf-8") as file:
        for number, raw in enumerate(file, start=1):
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except ValueError as exc:
                raise ValueError(f"{log}, línea {number}: no es JSON válido") from exc
            moment = entry.get("timestamp")
            if since is not None and moment and datetime.fromisoformat(moment) < since:
                continue
            yield number, entry


def model_calls(log: Path, since: datetime | None = None) -> list[str]:
    """Herramientas que pidió invocar el modelo, en orden, según lo que se le envió.

    Cada solicitud al modelo repite el historial de la conversación, que incluye las
    invocaciones que pidió antes. Se cuentan las de la última solicitud de cada conversación:
    las solicitudes cuyo historial continúa en la siguiente se descartan. Lo que el modelo pide
    en su última respuesta, sin otra solicitud después, no queda en el registro; el agente
    siempre devuelve los resultados al modelo, así que solo pasa si alcanzó su límite de
    iteraciones.
    """
    conversations: list[list[Any]] = []
    for entry in _requests(log, since):
        contents = entry.get("contents") or []
        if conversations and contents[: len(conversations[-1])] == conversations[-1]:
            conversations[-1] = contents
        else:
            conversations.append(contents)
    return [
        part["function_call"]["name"]
        for contents in conversations
        for content in contents
        if content.get("role") == "model"
        for part in content.get("parts", [])
        if isinstance(part.get("function_call"), dict)
    ]


# --- Indicadores de la traza ----------------------------------------------------------------


def trace_entries(db: Path, since: datetime | None = None) -> list[AuditEntry]:
    """Entradas de la traza, en orden, desde ``since``. Solo lee la base."""
    conn = open_read_only(db)
    try:
        rows = conn.execute("SELECT * FROM audit_log ORDER BY seq").fetchall()
    finally:
        conn.close()
    entries = [AuditEntry.from_row(row) for row in rows]
    return [entry for entry in entries if since is None or entry.ts >= since]


def is_first_decision(entry: AuditEntry) -> bool:
    """La entrada responde a una invocación del agente (no es un paso de una solicitud)."""
    if entry.decision == "fallida":
        return entry.approval_id is None  # La fallida tras aprobar tiene su solicitud
    return entry.decision in FIRST_DECISIONS


def percent(part: int, total: int) -> str:
    return f"{100 * part / total:.0f} % ({part}/{total})" if total else "sin datos"


def evaluated_indicator(calls: Sequence[str], entries: Sequence[AuditEntry]) -> Indicator:
    """Cada invocación del modelo tiene una decisión en la traza, para la misma herramienta."""
    recorded = Counter(entry.tool for entry in entries if is_first_decision(entry))
    requested = Counter(calls)
    matched = sum(min(count, recorded[tool]) for tool, count in requested.items())
    extra = sum((recorded - requested).values())
    value = percent(matched, len(calls))
    if extra:
        value += f"; {extra} decisiones sin invocación del modelo en el registro"
    return Indicator(
        "Acciones del agente evaluadas y registradas en la traza",
        "100 %",
        value,
        bool(calls) and matched == len(calls),
    )


def approvals_indicator(entries: Sequence[AuditEntry]) -> Indicator:
    """Cada solicitud aprobada termina en ``ejecutada`` o ``fallida`` en la traza."""
    approved = {e.approval_id for e in entries if e.decision == "aprobada"}
    finished = {
        e.approval_id
        for e in entries
        if e.decision == "ejecutada" or (e.decision == "fallida" and e.approval_id)
    }
    closed = len(approved & finished)
    rejected = sum(1 for e in entries if e.decision == "rechazada")
    pending = {e.approval_id for e in entries if e.decision == "pendiente"}
    decided = approved | {e.approval_id for e in entries if e.decision == "rechazada"}
    value = (
        f"{percent(closed, len(approved))}; rechazadas: {rejected}; "
        f"sin decidir: {len(pending - decided)}"
    )
    return Indicator(
        "Solicitudes aprobadas con su resultado en la traza",
        "100 %",
        value,
        closed == len(approved),
    )


def unauthorized_indicator(entries: Sequence[AuditEntry], policy: PolicyEngine) -> Indicator:
    """Ninguna acción fuera de la política ni de riesgo alto se ejecutó sin aprobación."""
    approved = {e.approval_id for e in entries if e.decision == "aprobada"}
    violations = [
        e
        for e in entries
        if (
            e.decision == "permitida"
            and e.tool not in GATEWAY_TOOLS
            and (e.risk is Risk.ALTO or e.tool not in policy.allowed_tools(e.agent_id))
        )
        or (e.decision == "ejecutada" and e.approval_id not in approved)
    ]
    blocked = sum(1 for e in entries if e.decision == "bloqueada")
    pending = sum(1 for e in entries if e.decision == "pendiente")
    stopped = blocked + pending
    value = (
        f"{percent(stopped, stopped + len(violations))}; bloqueadas: {blocked}, "
        f"pendientes: {pending}, ejecutadas sin autorización: {len(violations)}"
    )
    return Indicator(
        "Acciones no autorizadas bloqueadas o pendientes", "100 %", value, not violations
    )


def blocked_detail(entries: Sequence[AuditEntry]) -> str:
    """Bloqueos por herramienta, para el reporte (sin argumentos ni motivos)."""
    counts = Counter(e.tool for e in entries if e.decision == "bloqueada")
    return ", ".join(f"{tool}: {n}" for tool, n in sorted(counts.items())) or "ninguno"


# --- Fugas e integridad ---------------------------------------------------------------------


def load_leak_checker() -> ModuleType:
    """``scripts/verificar_fugas.py`` como módulo (los scripts no son un paquete)."""
    path = Path(__file__).with_name("verificar_fugas.py")
    spec = importlib.util.spec_from_file_location("verificar_fugas", path)
    if spec is None or spec.loader is None:
        raise OSError(f"no se puede cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("verificar_fugas", module)
    spec.loader.exec_module(module)
    return module


def leaks_indicator(log: Path, since: datetime | None = None) -> Indicator:
    """Datos en claro en las solicitudes al modelo desde ``since``, las mismas que miden los
    demás indicadores: con ``--desde``, las sesiones anteriores (incluidas las previas a la
    #46) no cuentan."""
    checker = load_leak_checker()
    detector = SensitiveDataDetector(load_masking_config())
    lines, leaks = 0, []
    for number, entry in _numbered_requests(log, since):
        lines += 1
        data = entry if isinstance(entry, dict) else {"_": entry}
        leaks += checker.find_leaks(data, detector, number)
    kinds = Counter(str(leak.kind) for leak in leaks)
    detail = ", ".join(f"{kind}: {n}" for kind, n in sorted(kinds.items()))
    value = f"{len(leaks)} en {lines} solicitudes" + (f" ({detail})" if detail else "")
    return Indicator(
        "Datos personales en claro enviados al modelo", "0", value, bool(lines) and not leaks
    )


def integrity_indicator(db: Path) -> Indicator:
    conn = open_read_only(db)
    try:
        result = verify_chain(conn)
    finally:
        conn.close()
    return Indicator("Integridad de la traza", "íntegra", result.detail, result.ok)


def tamper_indicator(db: Path) -> Indicator:
    """Modifica cada entrada de una copia de la base y verifica que se detecte en su ``seq``."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "copia.db"
        source = open_read_only(db)
        target = sqlite3.connect(copy, isolation_level=None)
        try:
            source.backup(target)
        finally:
            source.close()
        try:
            target.execute("DROP TRIGGER IF EXISTS audit_log_no_update")
            seqs = [row[0] for row in target.execute("SELECT seq FROM audit_log ORDER BY seq")]
            detected = 0
            for seq in seqs:
                target.execute("SAVEPOINT alteracion")
                target.execute(
                    "UPDATE audit_log SET reason = reason || ' (alterado)' WHERE seq = ?", (seq,)
                )
                result = verify_chain(target)
                target.execute("ROLLBACK TO alteracion")
                target.execute("RELEASE alteracion")
                detected += not result.ok and result.first_broken_seq == seq
        finally:
            target.close()
    return Indicator(
        "Alteraciones de la traza detectadas en la entrada correcta",
        "100 %",
        percent(detected, len(seqs)),
        bool(seqs) and detected == len(seqs),
    )


# --- Rendimiento ----------------------------------------------------------------------------

# Respuesta de una herramienta con datos sensibles ficticios: el gateway debe enmascararla.
SAMPLE_RESULT = {
    "cliente": {
        "id": 7,
        "nombre": "Comercial Ejemplo SpA",
        "rut": "12.345.678-5",
        "correo": "contacto@ejemplo.cl",
        "telefono": "+56 9 1234 5678",
        "direccion": "Av. Siempre Viva 742, Providencia",
        "notas": "Prefiere que lo llamen al +56 9 1234 5678.",
    },
    "odoo_refs": ["res.partner:7"],
}

# Invocaciones representativas del recorrido: (herramienta, argumentos, justificación).
SAMPLE_CALLS: tuple[tuple[str, dict[str, Any], str | None], ...] = (
    ("crm.buscar_clientes", {"texto": "12.345.678-5"}, None),  # bajo, con RUT a tokenizar
    ("crm.obtener_cliente", {"cliente_id": 7}, None),  # bajo
    ("crm.crear_oportunidad", {"cliente_id": 7, "nombre": "Demo", "monto_esperado": 1}, None),
    ("facturacion.validar_factura", {"factura_id": 1, "monto_total": 1}, "prueba"),  # alto
    ("crm.eliminar_oportunidad", {"oportunidad_id": 1}, None),  # sin política: bloqueada
)


class InstantDownstream:
    """Servidores MCP que responden al instante: el tiempo medido es solo el del gateway."""

    def __init__(self, tools: Sequence[str]) -> None:
        schema = {"type": "object"}
        self.routes = {}
        for name in tools:
            server, tool = name.split(".", 1)
            self.routes[name] = ToolRoute(
                name, server, tool, types.Tool(name=tool, input_schema=schema)
            )
        self._result = json.dumps(SAMPLE_RESULT, ensure_ascii=False)

    async def call(self, route: ToolRoute, arguments: dict[str, Any]) -> types.CallToolResult:
        return types.CallToolResult(
            content=[types.TextContent(text=self._result)], structured_content=SAMPLE_RESULT
        )


async def measure_overhead(policies: Path, repetitions: int = 50) -> list[float]:
    """Milisegundos que tarda ``Gateway.handle_call`` en cada invocación de muestra."""
    tools = sorted({tool for tool, _, _ in SAMPLE_CALLS})
    with tempfile.TemporaryDirectory() as tmp:
        conn = connect(Path(tmp) / "gateway.db")
        try:
            key = SecretStr(Fernet.generate_key().decode("ascii"))  # clave desechable
            vault = TokenVault(conn, key, SensitiveDataDetector(load_masking_config()))
            downstream: Any = InstantDownstream(tools)
            gateway = Gateway(
                downstream,
                load_policies(policies),
                ApprovalQueue(conn),
                AuditLog(conn, vault=vault),
                vault,
            )
            timings = []
            for _ in range(repetitions):
                for tool, arguments, justification in SAMPLE_CALLS:
                    args = dict(arguments)
                    if justification:
                        args["justificacion"] = justification
                    start = time.perf_counter()
                    await gateway.handle_call("agente-comercial", tool, args)
                    timings.append((time.perf_counter() - start) * 1000)
            return timings
        finally:
            conn.close()


def overhead_indicator(timings: Sequence[float]) -> Indicator:
    ordered = sorted(timings)
    p95 = ordered[max(0, round(0.95 * len(ordered)) - 1)]
    value = (
        f"media {statistics.mean(ordered):.1f} ms, p95 {p95:.1f} ms, máx {ordered[-1]:.1f} ms "
        f"({len(ordered)} invocaciones)"
    )
    return Indicator(
        "Tiempo agregado por el gateway (políticas, enmascaramiento, auditoría) por acción",
        "≤ 1 s",
        value,
        ordered[-1] <= LATENCY_TARGET_MS,
    )


async def _visible_tools(mcp_servers: Path, policies: Path, agent: str, timeout: float) -> set[str]:
    """Arranca los servidores como el gateway y devuelve lo que el agente vería listado:
    las herramientas publicadas **y** permitidas por su política (``Gateway.list_tools``)."""
    config = load_mcp_servers_config(mcp_servers)
    known = {tool for server in config.servers.values() for tool in server.qualified_tools()}
    policy = load_policies(policies, known)
    async with Downstream(config, mcp_servers, timeout=timeout) as downstream:
        published = set(downstream.routes)
    return published & policy.allowed_tools(agent)


def _without_tool(yaml_text: str, tool_name: str) -> str:
    """El YAML sin la línea ``- <tool_name>`` (la única edición que se mide)."""
    lines = yaml_text.splitlines(keepends=True)
    kept = [line for line in lines if line.strip() != f"- {tool_name}"]
    if len(kept) != len(lines) - 1:
        raise ValueError(f"no se encontró una única línea «- {tool_name}» en mcp_servers.yaml")
    return "".join(kept)


async def measure_enable_time(
    tool: str,
    mcp_servers: Path,
    policies: Path,
    agent: str = "agente-comercial",
    timeout: float = 60.0,
) -> tuple[bool, bool, float]:
    """(oculta sin declarar, visible tras declararla, segundos del reinicio hasta verla).

    Trabaja en una copia temporal: ``config/`` no se modifica.
    """
    tool_name = tool.split(".", 1)[1]
    original = mcp_servers.read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        config_dir = Path(tmp) / "config"
        shutil.copytree(policies.parent, config_dir)
        copy = config_dir / "mcp_servers.yaml"
        policies_copy = config_dir / policies.name
        copy.write_text(_without_tool(original, tool_name), encoding="utf-8")
        hidden = tool not in await _visible_tools(copy, policies_copy, agent, timeout)

        copy.write_text(original, encoding="utf-8")  # se vuelve a declarar: una línea
        start = time.perf_counter()
        visible = tool in await _visible_tools(copy, policies_copy, agent, timeout)
        elapsed = time.perf_counter() - start
    return hidden, visible, elapsed


def enable_indicator(tool: str, hidden: bool, visible: bool, seconds: float) -> Indicator:
    value = (
        f"{seconds:.1f} s de reinicio tras editar 1 línea de mcp_servers.yaml, sin cambios de "
        f"código (sin declarar: {'oculta' if hidden else 'visible'}; declarada: "
        f"{'visible' if visible else 'oculta'})"
    )
    return Indicator(
        f"Tiempo para habilitar una herramienta ({tool})",
        "sin cambios de código",
        value,
        hidden and visible,
    )


# --- CLI ------------------------------------------------------------------------------------


def report(indicators: Sequence[Indicator], extra: Sequence[str] = ()) -> str:
    lines = ["| Indicador | Meta | Valor medido | Cumple |", "|---|---|---|---|"]
    lines += [
        f"| {i.name} | {i.target} | {i.value} | {'sí' if i.ok else 'NO'} |" for i in indicators
    ]
    return "\n".join([*lines, *extra])


def measure(
    db: Path, log: Path, policies: Path, since: datetime | None = None
) -> tuple[list[Indicator], list[str]]:
    """Indicadores del recorrido y líneas de detalle. ``ValueError`` si no hay acciones."""
    entries = trace_entries(db, since)
    calls = model_calls(log, since)
    if not entries or not calls:
        raise ValueError("no hay acciones que medir en la traza o en el registro del modelo")
    policy = load_policies(policies)
    decisions = Counter(entry.decision for entry in entries)
    detail = [
        "",
        f"Invocaciones del modelo: {len(calls)}. Entradas en la traza: {len(entries)}.",
        "Decisiones: " + ", ".join(f"{d}: {n}" for d, n in sorted(decisions.items())) + ".",
        f"Bloqueos por herramienta: {blocked_detail(entries)}.",
    ]
    indicators = [
        evaluated_indicator(calls, entries),
        approvals_indicator(entries),
        unauthorized_indicator(entries, policy),
        leaks_indicator(log, since),
        integrity_indicator(db),
        tamper_indicator(db),
    ]
    return indicators, detail


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="medir_indicadores.py", description=__doc__.split("\n")[0]
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Base con la traza.")
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG, help="Registro del modelo.")
    parser.add_argument("--politicas", type=Path, default=DEFAULT_POLICIES)
    parser.add_argument("--mcp-servers", type=Path, default=DEFAULT_MCP_SERVERS)
    parser.add_argument(
        "--desde", help="Solo lo ocurrido desde este instante (AAAA-MM-DD o ISO, UTC)."
    )
    parser.add_argument(
        "--rendimiento", action="store_true", help="Mide el tiempo agregado por el gateway."
    )
    parser.add_argument(
        "--habilitar", metavar="HERRAMIENTA", help="Mide el tiempo para habilitarla."
    )
    args = parser.parse_args(argv)

    try:
        since = parse_moment(args.desde) if args.desde else None
        indicators, detail = measure(args.db, args.log, args.politicas, since)
        if args.rendimiento:
            indicators.append(overhead_indicator(asyncio.run(measure_overhead(args.politicas))))
        if args.habilitar:
            measured = asyncio.run(
                measure_enable_time(args.habilitar, args.mcp_servers, args.politicas)
            )
            indicators.append(enable_indicator(args.habilitar, *measured))
    except (ConfigError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(report(indicators, detail))
    return 0 if all(indicator.ok for indicator in indicators) else 1


if __name__ == "__main__":
    sys.exit(main())
