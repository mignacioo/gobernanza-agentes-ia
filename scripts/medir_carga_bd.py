"""Mide las pruebas de carga de la base del gateway (BD-01 a BD-06, #109, ``docs/pruebas.md`` §6.3).

Crea una base temporal con el esquema y las funciones de la aplicación (``ApprovalQueue`` y
``AuditLog``) y la llena con datos ficticios: tres agentes, tres herramientas, decisiones
permitidas y bloqueadas, y una solicitud de riesgo alto con su entrada cada diez acciones.
Nunca abre ``data/gateway.db``.

Escenarios:

- **BD-01** bandeja de solicitudes pendientes (``ApprovalQueue.list``).
- **BD-02** historial de una solicitud (``approvals LEFT JOIN audit_log``).
- **BD-03** inserción de la traza completa y consistencia de la cadena al terminar.
- **BD-04** escritores y lectores simultáneos, cada uno con su conexión: errores e integridad.
- **BD-05** verificación de la cadena completa y detección de una alteración, hecha en una
  copia sin los *triggers*.
- **BD-06** consultas de la traza acumulada con los filtros del panel (página de 100).

Cada consulta se repite ``--repeticiones`` veces; se informa la mediana, el p95 y el máximo.

Uso, desde la raíz del repositorio::

    uv run python scripts/medir_carga_bd.py
    uv run python scripts/medir_carga_bd.py --entradas 5000 --repeticiones 100

Termina con 0 si la cadena queda íntegra, la alteración se detecta en la entrada exacta y la
concurrencia no produce errores; con 1 en otro caso. Solo imprime conteos y tiempos.
"""

import argparse
import platform
import shutil
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from gateway.approvals import ApprovalQueue
from gateway.audit import AuditEvent, AuditFilter, AuditLog, verify_chain
from gateway.db import connect
from gateway.policy import Risk

AGENTS = ("agente-comercial", "agente-cobranza", "agente-soporte")
TOOLS = ("crm.buscar_clientes", "crm.listar_oportunidades", "facturacion.crear_borrador")
HIGH_RISK_TOOL = "facturacion.validar_factura"
PAGE = 100
WRITERS = READERS = 4
WRITES_PER_WRITER = 50

# Misma consulta que el ejemplo de la sección 5.2.3 del informe.
HISTORY_SQL = (
    "SELECT a.id, a.status, a.tool, a.args_masked, a.justification, l.seq AS entrada, l.ts,"
    " l.decision, l.approver FROM approvals a LEFT JOIN audit_log l ON l.approval_id = a.id"
    " WHERE a.id = ? ORDER BY l.seq"
)


@dataclass(frozen=True)
class Result:
    """Resultado de un escenario: identificador, descripción, valor medido y si cumple."""

    id: str
    scenario: str
    value: str
    ok: bool = True


def summary(samples: list[float]) -> str:
    """Mediana, p95 y máximo de ``samples`` (segundos), en milisegundos."""
    ms = sorted(sample * 1000 for sample in samples)
    p95 = ms[max(0, int(len(ms) * 0.95) - 1)]
    return f"mediana {statistics.median(ms):.3f} ms · p95 {p95:.3f} ms · máx {ms[-1]:.3f} ms"


def timed(action: Callable[[], object], repetitions: int) -> list[float]:
    """Tiempo de cada una de ``repetitions`` ejecuciones de ``action``, en segundos."""
    samples = []
    for _ in range(repetitions):
        start = time.perf_counter()
        action()
        samples.append(time.perf_counter() - start)
    return samples


def fill(queue: ApprovalQueue, log: AuditLog, entries: int) -> tuple[list[str], list[float]]:
    """Agrega ``entries`` entradas ficticias a la traza; devuelve las solicitudes y los tiempos.

    Una de cada diez acciones es de riesgo alto: crea su solicitud y su entrada ``pendiente``.
    Del resto, una de cada siete queda ``bloqueada``.
    """
    approvals: list[str] = []
    samples: list[float] = []
    for n in range(entries):
        agent, tool = AGENTS[n % len(AGENTS)], TOOLS[n % len(TOOLS)]
        start = time.perf_counter()
        if n % 10 == 0:
            args, refs = {"factura_id": n}, [f"account.move:{n}"]
            approval = queue.create(
                agent_id=agent,
                tool=HIGH_RISK_TOOL,
                args_masked=args,
                risk=Risk.ALTO,
                justification="El cliente lo pidió.",
                odoo_refs=refs,
            )
            approvals.append(approval.id)
            event = AuditEvent(
                agent_id=agent,
                tool=HIGH_RISK_TOOL,
                decision="pendiente",
                risk=Risk.ALTO,
                reason="riesgo alto",
                args_masked=args,
                odoo_refs=refs,
                approval_id=approval.id,
            )
        else:
            event = AuditEvent(
                agent_id=agent,
                tool=tool,
                decision="bloqueada" if n % 7 == 0 else "permitida",
                risk=Risk.BAJO,
                reason=f"motivo {n}",
                args_masked={"texto": f"consulta {n}"},
                odoo_refs=[f"res.partner:{n}"],
            )
        log.append(event)
        samples.append(time.perf_counter() - start)
    return approvals, samples


def tamper_copy(path: Path, seq: int) -> int | None:
    """Altera la entrada ``seq`` en una copia de la base sin *triggers* y verifica la copia.

    Devuelve la primera entrada que señala la verificación (``None`` si no detecta nada).
    """
    copy = path.with_name("copia.db")
    shutil.copy(path, copy)
    conn = sqlite3.connect(copy)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("DROP TRIGGER audit_log_no_update")
        # Cambia la decisión por otra distinta, para que el UPDATE altere de verdad la fila.
        conn.execute(
            "UPDATE audit_log SET decision = CASE decision WHEN 'aprobada' THEN 'rechazada'"
            " ELSE 'aprobada' END WHERE seq = ?",
            (seq,),
        )
        conn.commit()
        return verify_chain(conn).first_broken_seq
    finally:
        conn.close()


def concurrency(path: Path) -> tuple[float, int, list[str]]:
    """Escritores y lectores simultáneos, cada uno con su conexión.

    Devuelve el tiempo de las escrituras, la cantidad de lecturas hechas mientras tanto y los
    errores (como texto).
    """
    errors: list[str] = []
    reads = [0]
    lock = threading.Lock()
    stop = threading.Event()

    def writer(n: int) -> None:
        try:
            log = AuditLog(connect(path))
            for i in range(WRITES_PER_WRITER):
                log.append(
                    AuditEvent(
                        agent_id=AGENTS[n % len(AGENTS)],
                        tool=TOOLS[n % len(TOOLS)],
                        decision="permitida",
                        risk=Risk.BAJO,
                        reason=f"concurrente {n}-{i}",
                    )
                )
        except Exception as exc:  # noqa: BLE001 - se informa cualquier error
            errors.append(type(exc).__name__)

    def reader() -> None:
        try:
            log, queue = AuditLog(connect(path)), ApprovalQueue(connect(path))
            while not stop.is_set():
                log.query(AuditFilter(agent_id=AGENTS[0]), limit=PAGE)
                queue.list("pendiente")
                with lock:
                    reads[0] += 1
        except Exception as exc:  # noqa: BLE001 - se informa cualquier error
            errors.append(type(exc).__name__)

    readers = [threading.Thread(target=reader) for _ in range(READERS)]
    writers = [threading.Thread(target=writer, args=(n,)) for n in range(WRITERS)]
    start = time.perf_counter()
    for thread in readers + writers:
        thread.start()
    for thread in writers:
        thread.join()
    elapsed = time.perf_counter() - start
    stop.set()
    for thread in readers:
        thread.join()
    return elapsed, reads[0], errors


def measure(workdir: Path, entries: int, repetitions: int) -> list[Result]:
    """Ejecuta BD-01 a BD-06 sobre una base nueva en ``workdir``."""
    path = workdir / "gateway.db"
    conn = connect(path)
    queue, log = ApprovalQueue(conn), AuditLog(conn)
    results: list[Result] = []

    approvals, inserts = fill(queue, log, entries)
    check = verify_chain(conn)
    results.append(
        Result(
            "BD-03",
            f"Insertar {entries} entradas",
            f"{sum(inserts):.3f} s en total; por entrada: {summary(inserts)};"
            f" cadena íntegra: {check.checked} de {entries}",
            check.ok and check.checked == entries,
        )
    )

    pending = len(queue.list("pendiente"))
    samples = timed(partial(queue.list, "pendiente"), repetitions)
    results.append(Result("BD-01", f"Solicitudes pendientes ({pending})", summary(samples)))

    target = approvals[len(approvals) // 2]
    samples = timed(lambda: conn.execute(HISTORY_SQL, (target,)).fetchall(), repetitions)
    results.append(Result("BD-02", "Historial de una solicitud", summary(samples)))

    since = datetime.now(UTC) - timedelta(days=1)
    filters = {
        "sin filtro": AuditFilter(),
        "por agente": AuditFilter(agent_id=AGENTS[0]),
        "por decisión": AuditFilter(decision="bloqueada"),
        "por fecha y agente": AuditFilter(since=since, agent_id=AGENTS[1]),
    }
    for name, audit_filter in filters.items():
        total = log.query(audit_filter, limit=PAGE).total
        samples = timed(partial(log.query, audit_filter, limit=PAGE), repetitions)
        results.append(Result("BD-06", f"Traza {name} ({total} coincidencias)", summary(samples)))

    samples = timed(partial(verify_chain, conn), max(1, repetitions // 10))
    results.append(Result("BD-05", f"Verificar {entries} entradas", summary(samples)))
    conn.execute("PRAGMA wal_checkpoint(FULL)")  # la copia debe incluir lo que está en el WAL
    seq = (entries + 1) // 2
    flagged = tamper_copy(path, seq)
    results.append(
        Result(
            "BD-05",
            f"Alterar la entrada {seq} en una copia",
            f"entrada señalada: {flagged}",
            flagged == seq,
        )
    )

    elapsed, reads, errors = concurrency(path)
    check = verify_chain(conn)
    writes = WRITERS * WRITES_PER_WRITER
    results.append(
        Result(
            "BD-04",
            f"{WRITERS} escritores ({writes} inserciones) y {READERS} lectores",
            f"{elapsed:.3f} s, {reads} lecturas simultáneas, {len(errors)} errores;"
            f" cadena íntegra: {check.checked} de {entries + writes}",
            not errors and check.ok and check.checked == entries + writes,
        )
    )
    conn.close()
    return sorted(results, key=lambda result: result.id)


def report(results: list[Result]) -> str:
    """Texto con el entorno y una línea por escenario."""
    lines = [
        f"SQLite {sqlite3.sqlite_version} · Python {platform.python_version()}"
        f" · {platform.system()} {platform.machine()}"
    ]
    for result in results:
        mark = "ok" if result.ok else "FALLA"
        lines.append(f"[{mark}] {result.id} {result.scenario}: {result.value}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="medir_carga_bd.py", description=__doc__.split("\n")[0])
    parser.add_argument("--entradas", type=int, default=1000, help="Entradas de la traza.")
    parser.add_argument(
        "--repeticiones", type=int, default=200, help="Repeticiones de cada consulta."
    )
    args = parser.parse_args(argv)
    if args.entradas < 2 or args.repeticiones < 1:
        parser.error("--entradas debe ser al menos 2 y --repeticiones al menos 1")

    workdir = Path(tempfile.mkdtemp(prefix="carga_bd_"))
    try:
        results = measure(workdir, args.entradas, args.repeticiones)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    print(report(results))
    return 0 if all(result.ok for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
