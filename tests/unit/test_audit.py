"""Pruebas de la traza de auditoría encadenada (#47, historia #18; RS-AUD-01 y RS-AUD-02).

Dos partes:

- ``AuditLog``: hash encadenado, *triggers* de solo inserción, concurrencia y datos sensibles.
- ``Gateway``: cada rama de ``handle_call`` y cada decisión de aprobación deja exactamente una
  entrada. Una prueba recorre todos los caminos y comprueba, trazando la ejecución, que cada
  ``return`` de esas funciones se alcanzó: si alguien agrega una rama sin caso, falla.

El gateway usa un servidor downstream falso (sin subprocesos) y una base SQLite temporal.
"""

import ast
import hashlib
import inspect
import json
import sqlite3
import sys
import textwrap
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import mcp_types as types
import pytest

from common.rut import format_rut
from gateway.app import JUSTIFICATION, QUERY_REQUEST, UNKNOWN_AGENT, Gateway
from gateway.approvals import ApprovalQueue, SelfDecision
from gateway.audit import (
    DECISIONS,
    GENESIS_HASH,
    INSERT,
    AuditEntry,
    AuditEvent,
    AuditLog,
    canonical_json,
    extract_odoo_refs,
    row_hash,
)
from gateway.db import connect
from gateway.downstream import DownstreamUnavailable, ToolRoute
from gateway.masking.detectors import SensitiveDataDetector, load_masking_config
from gateway.masking.vault import TokenVault, load_vault_key
from gateway.policy import Risk, load_policies

AGENT = "agente-comercial"
OTHER = "agente-consulta"

# Datos personales ficticios para comprobar que no quedan en claro en la traza.
RUT = format_rut(12_345_678)
EMAIL = "ana.perez@ejemplo.cl"
PHONE = "+56 9 1234 5678"
# Token con el formato de la bóveda, pero que no está en ella (#46).
MISSING_FROM_VAULT = "<RUT_abcdef>"


@pytest.fixture
def detector() -> SensitiveDataDetector:
    return SensitiveDataDetector(load_masking_config())


@pytest.fixture
def audit(tmp_path: Path, detector: SensitiveDataDetector) -> AuditLog:
    return AuditLog(connect(tmp_path / "gateway.db"), detector)


def event(n: int = 0, **changes: Any) -> AuditEvent:
    fields: dict[str, Any] = {
        "agent_id": AGENT,
        "tool": "crm.buscar_clientes",
        "decision": "permitida",
        "risk": Risk.BAJO,
        "reason": f"motivo {n}",
        "args_masked": {"texto": f"consulta {n}"},
        "odoo_refs": [f"res.partner:{n}"],
    }
    return AuditEvent(**(fields | changes))


def raw_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM audit_log ORDER BY seq").fetchall()


def assert_valid_chain(rows: list[sqlite3.Row]) -> None:
    """Lo que verificará #49: secuencia sin huecos, enlaces y hashes correctos."""
    prev = GENESIS_HASH
    for number, row in enumerate(rows, start=1):
        assert row["seq"] == number
        assert row["prev_hash"] == prev
        assert row["hash"] == row_hash(row)
        prev = row["hash"]


# --- AuditLog ----------------------------------------------------------------------------


def test_first_entry_has_every_field_and_genesis_prev_hash(audit: AuditLog) -> None:
    entry = audit.append(event(approver="supervisor1", approval_id=None, odoo_refs=["crm.lead:44"]))

    assert entry.seq == 1
    assert entry.prev_hash == GENESIS_HASH == "0" * 64
    assert entry.ts.tzinfo is not None and entry.ts.utcoffset().total_seconds() == 0
    assert (entry.agent_id, entry.tool, entry.decision, entry.risk) == (
        AGENT,
        "crm.buscar_clientes",
        "permitida",
        Risk.BAJO,
    )
    assert (entry.args_masked, entry.odoo_refs) == ({"texto": "consulta 0"}, ["crm.lead:44"])
    assert (entry.reason, entry.approver, entry.approval_id) == ("motivo 0", "supervisor1", None)
    [row] = raw_rows(audit.conn)
    assert entry == AuditEntry.from_row(row)


def test_hash_is_sha256_of_prev_hash_and_canonical_row(audit: AuditLog) -> None:
    """Especificación: SHA-256(prev_hash + JSON canónico de la fila sin hash), UTF-8."""
    audit.append(event(1, reason="acción con tilde: aprobación"))
    [row] = raw_rows(audit.conn)
    fields = {key: row[key] for key in row.keys() if key != "hash"}
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    expected = hashlib.sha256((GENESIS_HASH + canonical).encode("utf-8")).hexdigest()
    assert row["hash"] == expected
    assert row["args_masked"] == canonical_json({"texto": "consulta 1"})  # se guarda canónico


def test_each_entry_links_to_the_previous_one(audit: AuditLog) -> None:
    entries = [audit.append(event(n)) for n in range(5)]

    assert [entry.seq for entry in entries] == [1, 2, 3, 4, 5]
    assert [entry.prev_hash for entry in entries[1:]] == [entry.hash for entry in entries[:-1]]
    assert audit.entries() == entries
    assert_valid_chain(raw_rows(audit.conn))


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_log SET decision = 'permitida' WHERE seq = 1",
        "UPDATE audit_log SET reason = 'otro motivo'",
        "DELETE FROM audit_log WHERE seq = 1",
        "DELETE FROM audit_log",
    ],
)
def test_triggers_reject_update_and_delete(audit: AuditLog, statement: str) -> None:
    """RS-AUD-01, amenaza DB-01: la traza es de solo inserción."""
    audit.append(event(1, decision="bloqueada"))

    with pytest.raises(sqlite3.DatabaseError, match="solo inserción"):
        audit.conn.execute(statement)
    [row] = raw_rows(audit.conn)
    assert (row["decision"], row["reason"]) == ("bloqueada", "motivo 1")


def test_tampering_that_bypasses_the_triggers_breaks_the_chain(audit: AuditLog) -> None:
    """Amenaza DB-02: quien edite el archivo sin los *triggers* deja un hash que no cuadra."""
    for n in range(3):
        audit.append(event(n))
    audit.conn.execute("DROP TRIGGER audit_log_no_update")
    audit.conn.execute("UPDATE audit_log SET decision = 'aprobada' WHERE seq = 2")

    rows = raw_rows(audit.conn)
    assert [row["hash"] == row_hash(row) for row in rows] == [True, False, True]


def test_unknown_decision_is_rejected_and_nothing_is_written(audit: AuditLog) -> None:
    with pytest.raises(ValueError, match="decisión desconocida"):
        audit.append(event(decision="expirada"))
    assert audit.entries() == []


def test_two_entries_cannot_share_the_previous_hash(audit: AuditLog) -> None:
    """La cadena no se puede bifurcar: ``prev_hash`` es único."""
    first = audit.append(event(1))
    row = dict(raw_rows(audit.conn)[0]) | {"seq": 2, "hash": "f" * 64}
    with pytest.raises(sqlite3.IntegrityError):
        audit.conn.execute(INSERT, row)
    assert audit.entries() == [first]


def test_concurrent_appends_keep_the_chain_intact(tmp_path: Path) -> None:
    """Amenaza DB-06: hilos con su propia conexión (como procesos) y otros que comparten una.

    Cada inserción es una transacción ``IMMEDIATE``: nunca dos entradas leen el mismo último
    hash, así que la cadena queda completa y sin bifurcaciones.
    """
    path = tmp_path / "gateway.db"
    shared = AuditLog(connect(path))
    per_thread = 25

    def writer(n: int) -> None:
        log = shared if n % 2 else AuditLog(connect(path))
        for i in range(per_thread):
            log.append(event(n * 100 + i))

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    rows = raw_rows(connect(path))
    assert len(rows) == 8 * per_thread
    assert_valid_chain(rows)


def test_existing_database_keeps_its_approvals(tmp_path: Path) -> None:
    """La tabla se crea con ``IF NOT EXISTS``: una base anterior a #47 no pierde la cola."""
    path = tmp_path / "gateway.db"
    old = ApprovalQueue(connect(path))
    approval = old.create(agent_id=AGENT, tool="uno.eco", args_masked={}, risk=Risk.ALTO)
    old.conn.close()

    conn = connect(path)
    AuditLog(conn).append(event(approval_id=approval.id))
    AuditLog(conn)  # Crear la traza de nuevo no borra nada

    assert ApprovalQueue(conn).get(approval.id).status == "pendiente"
    assert [entry.approval_id for entry in AuditLog(conn).entries()] == [approval.id]


def test_entry_with_unknown_approval_is_rejected(audit: AuditLog) -> None:
    """BD-S01 (#107): la clave foránea se aplica; no se referencia una solicitud inexistente."""
    assert audit.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        audit.append(event(approval_id="no-existe"))
    assert audit.entries() == []
    assert audit.conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_sensitive_data_is_redacted_before_it_is_stored(audit: AuditLog) -> None:
    """RS-AUD-02: los datos sensibles se reemplazan por su tipo (por campo y por patrón)."""
    entry = audit.append(
        event(
            args_masked={
                "email": EMAIL,
                "telefono": PHONE,
                "nota": f"Cliente con RUT {RUT}, avisar a {EMAIL}",
                "monto": 1_000_000,
            },
            reason=f"comentario: llamar al {PHONE}",
        )
    )

    assert entry.args_masked == {
        "email": "[email]",
        "telefono": "[phone]",
        "nota": "Cliente con RUT [rut], avisar a [email]",
        "monto": 1_000_000,
    }
    assert entry.reason == "comentario: llamar al [phone]"
    dump = json.dumps([dict(row) for row in raw_rows(audit.conn)], ensure_ascii=False)
    assert all(value not in dump for value in (RUT, EMAIL, PHONE))


def test_only_well_formed_odoo_refs_are_kept() -> None:
    data = {"odoo_refs": ["crm.lead:44", "mail.message:7", EMAIL, "crm.lead:x", 5]}
    assert extract_odoo_refs(data) == ["crm.lead:44", "mail.message:7"]
    assert extract_odoo_refs({"sin_refs": True}) == []
    assert extract_odoo_refs(["crm.lead:1"]) == []


# --- Gateway: todas las ramas quedan en la traza -----------------------------------------

POLICIES = """
default: deny
agents:
  agente-comercial:
    tools:
      crm.buscar:
        risk: bajo
        deny_if: {field: texto, eq: "borrar todo"}
      crm.actualizar: {risk: medio}
      crm.validar: {risk: alto, require_justification: true}
      crm.fantasma: {risk: bajo}
"""

SCHEMA = {"type": "object", "properties": {"texto": {"type": "string"}}}
PUBLISHED = ("buscar", "actualizar", "validar")


class FakeDownstream:
    """Servidor downstream falso: responde con ``odoo_refs`` o simula estar caído."""

    def __init__(self) -> None:
        self.down = False
        self.routes = {
            f"crm.{name}": ToolRoute(
                f"crm.{name}", "crm", name, types.Tool(name=name, input_schema=SCHEMA)
            )
            for name in PUBLISHED
        }

    async def call(self, route: ToolRoute, arguments: dict[str, Any]) -> types.CallToolResult:
        if self.down:
            raise DownstreamUnavailable("el servidor crm no respondió; intenta más tarde")
        payload = {"ok": True, "odoo_refs": ["res.partner:7", "crm.lead:44"]}
        return types.CallToolResult(
            content=[types.TextContent(text=json.dumps(payload))], structured_content=payload
        )


def build_gateway(folder: Path, detector: SensitiveDataDetector | None = None) -> Gateway:
    policies = folder / "policies.yaml"
    policies.write_text(POLICIES, encoding="utf-8")
    conn = connect(folder / "gateway.db")
    downstream: Any = FakeDownstream()
    # Bóveda con la clave de prueba de tests/conftest.py (#46).
    vault = TokenVault(conn, load_vault_key(), SensitiveDataDetector(load_masking_config()))
    return Gateway(
        downstream, load_policies(policies), ApprovalQueue(conn), AuditLog(conn, detector), vault
    )


@pytest.fixture
def gateway(tmp_path: Path, detector: SensitiveDataDetector) -> Gateway:
    return build_gateway(tmp_path, detector)


def entries(gateway: Gateway) -> list[AuditEntry]:
    return gateway.audit_log.entries()


async def pending(gateway: Gateway) -> str:
    """Crea una solicitud de riesgo alto y devuelve su id."""
    result = await gateway.handle_call(
        AGENT, "crm.validar", {"texto": "factura", JUSTIFICATION: "El cliente lo pidió."}
    )
    return json.loads(result.content[0].text)["solicitud_id"]


async def pending_with_unknown_token(gateway: Gateway) -> str:
    """Solicitud cuyo argumento es un token que no está en la bóveda (por ejemplo, de otra
    base): no debería ocurrir, pero al aprobarla no puede llegar a Odoo."""
    approval = gateway.approvals.create(
        agent_id=AGENT,
        tool="crm.validar",
        args_masked={"texto": MISSING_FROM_VAULT},
        risk=Risk.ALTO,
        justification="El cliente lo pidió.",
    )
    return approval.id


async def set_down(gateway: Gateway) -> None:
    gateway.downstream.down = True


async def nothing(gateway: Gateway) -> None:
    return None


@dataclass(frozen=True)
class Case:
    name: str
    action: Callable[[Gateway, str], Awaitable[Any]]  # (gateway, id de la solicitud previa)
    expected: list[tuple[str, Risk]]  # (decisión, riesgo) de las entradas nuevas
    setup: Callable[[Gateway], Awaitable[Any]] = nothing


def call(agent: str | None, tool: str, arguments: dict[str, Any] | None = None):
    return lambda gateway, _: gateway.handle_call(agent, tool, arguments)


async def query_own(gateway: Gateway, approval_id: str) -> None:
    await gateway.handle_call(AGENT, QUERY_REQUEST, {"solicitud_id": approval_id})


async def approve_while_down(gateway: Gateway, approval_id: str) -> None:
    await set_down(gateway)
    await gateway.approve(approval_id, "supervisor1", None)


async def approve_after_route_vanished(gateway: Gateway, approval_id: str) -> None:
    del gateway.downstream.routes["crm.validar"]
    await gateway.approve(approval_id, "supervisor1", None)


CASES = [
    # Ramas de handle_call
    Case("sin-agente", call(None, "crm.buscar", {}), [("bloqueada", Risk.ALTO)]),
    Case("consulta-sin-politica", call(OTHER, QUERY_REQUEST, {}), [("bloqueada", Risk.ALTO)]),
    Case("consulta-propia", query_own, [("permitida", Risk.BAJO)], setup=pending),
    Case(
        "consulta-inexistente",
        call(AGENT, QUERY_REQUEST, {"solicitud_id": "no-existe"}),
        [("bloqueada", Risk.BAJO)],
    ),
    Case("sin-politica", call(AGENT, "crm.eliminar", {}), [("bloqueada", Risk.ALTO)]),
    Case(
        "deny-if",
        call(AGENT, "crm.buscar", {"texto": "borrar todo"}),
        [("bloqueada", Risk.BAJO)],
    ),
    Case("sin-justificacion", call(AGENT, "crm.validar", {}), [("bloqueada", Risk.ALTO)]),
    Case("no-publicada", call(AGENT, "crm.fantasma", {}), [("fallida", Risk.BAJO)]),
    Case(
        "argumentos-invalidos", call(AGENT, "crm.buscar", {"texto": 5}), [("bloqueada", Risk.BAJO)]
    ),
    Case(
        "token-desconocido",
        call(AGENT, "crm.buscar", {"texto": MISSING_FROM_VAULT}),
        [("bloqueada", Risk.ALTO)],
    ),
    Case("riesgo-alto", lambda gateway, _: pending(gateway), [("pendiente", Risk.ALTO)]),
    Case("servidor-caido", call(AGENT, "crm.buscar", {}), [("fallida", Risk.BAJO)], set_down),
    Case("riesgo-bajo", call(AGENT, "crm.buscar", {"texto": "x"}), [("permitida", Risk.BAJO)]),
    Case("riesgo-medio", call(AGENT, "crm.actualizar", {}), [("permitida", Risk.MEDIO)]),
    # Decisiones de aprobación
    Case(
        "aprobar-y-ejecutar",
        lambda gateway, approval_id: gateway.approve(approval_id, "supervisor1", "Revisado"),
        [("aprobada", Risk.ALTO), ("ejecutada", Risk.ALTO)],
        setup=pending,
    ),
    Case(
        "aprobar-servidor-caido",
        approve_while_down,
        [("aprobada", Risk.ALTO), ("fallida", Risk.ALTO)],
        setup=pending,
    ),
    Case(
        "aprobar-herramienta-retirada",
        approve_after_route_vanished,
        [("aprobada", Risk.ALTO), ("fallida", Risk.ALTO)],
        setup=pending,
    ),
    Case(
        "aprobar-token-desconocido",
        lambda gateway, approval_id: gateway.approve(approval_id, "supervisor1", None),
        [("aprobada", Risk.ALTO), ("fallida", Risk.ALTO)],
        setup=pending_with_unknown_token,
    ),
    Case(
        "rechazar",
        lambda gateway, approval_id: gateway.reject(approval_id, "supervisor1", "No procede"),
        [("rechazada", Risk.ALTO)],
        setup=pending,
    ),
]


async def run_case(gateway: Gateway, case: Case) -> list[AuditEntry]:
    """Ejecuta el caso y devuelve solo las entradas que agregó su acción."""
    approval_id = await case.setup(gateway)
    before = len(entries(gateway))
    await case.action(gateway, approval_id)
    return entries(gateway)[before:]


@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
async def test_every_branch_leaves_its_entry(gateway: Gateway, case: Case) -> None:
    new = await run_case(gateway, case)
    assert [(entry.decision, entry.risk) for entry in new] == case.expected
    assert_valid_chain(raw_rows(gateway.audit_log.conn))


TRACED = (
    Gateway.handle_call,
    Gateway.query_request,
    Gateway.request_approval,
    Gateway.approve,
    Gateway.reject,
    Gateway._finish,
)


def return_lines(function: Callable[..., Any]) -> set[int]:
    """Números de línea (en el archivo) de cada ``return`` de la función."""
    lines, first = inspect.getsourcelines(function)
    tree = ast.parse(textwrap.dedent("".join(lines)))
    return {node.lineno + first - 1 for node in ast.walk(tree) if isinstance(node, ast.Return)}


async def test_no_branch_of_handle_call_goes_unaudited(tmp_path: Path) -> None:
    """Criterio de #47: recorre todos los caminos y comprueba que cada ``return`` de
    ``handle_call`` (y de las decisiones de aprobación) se ejecutó en algún caso. Si se agrega
    una rama nueva sin su caso en ``CASES``, esta prueba falla."""
    codes = {function.__code__ for function in TRACED}
    executed: set[int] = set()

    def local(frame: Any, event_name: str, arg: Any) -> Any:
        if event_name == "line":
            executed.add(frame.f_lineno)
        return local

    def tracer(frame: Any, event_name: str, arg: Any) -> Any:
        return local if frame.f_code in codes else None

    for number, case in enumerate(CASES):
        folder = tmp_path / str(number)
        folder.mkdir()
        gateway = build_gateway(folder)
        previous = sys.gettrace()
        sys.settrace(tracer)
        try:
            new = await run_case(gateway, case)
        finally:
            sys.settrace(previous)
        assert len(new) == len(case.expected), case.name

    missing = set().union(*(return_lines(function) for function in TRACED)) - executed
    assert not missing, f"líneas return sin caso en CASES: {sorted(missing)}"


# --- Gateway: contenido de las entradas -----------------------------------------------------


async def test_allowed_call_records_arguments_risk_and_odoo_refs(gateway: Gateway) -> None:
    """Historias #11, #12 y #13: la traza guarda el riesgo y los registros de Odoo tocados."""
    await gateway.handle_call(AGENT, "crm.actualizar", {"texto": "x", JUSTIFICATION: "motivo"})

    [entry] = entries(gateway)
    assert (entry.agent_id, entry.tool, entry.decision, entry.risk) == (
        AGENT,
        "crm.actualizar",
        "permitida",
        Risk.MEDIO,
    )
    assert entry.args_masked == {"texto": "x"}  # sin la justificación
    assert entry.odoo_refs == ["res.partner:7", "crm.lead:44"]
    assert entry.reason and (entry.approver, entry.approval_id) == (None, None)


async def test_approval_decisions_record_the_approver(gateway: Gateway) -> None:
    """Amenaza PA-06: cada aprobación queda con su aprobador, la solicitud y el motivo."""
    approval_id = await pending(gateway)
    await gateway.approve(approval_id, "supervisor1", "Revisado con el cliente")
    rejected_id = await pending(gateway)
    await gateway.reject(rejected_id, "supervisor2", "No corresponde")

    rows = [(e.decision, e.approver, e.approval_id, e.odoo_refs) for e in entries(gateway)]
    assert rows == [
        ("pendiente", None, approval_id, []),
        ("aprobada", "supervisor1", approval_id, []),
        ("ejecutada", "supervisor1", approval_id, ["res.partner:7", "crm.lead:44"]),
        ("pendiente", None, rejected_id, []),
        ("rechazada", "supervisor2", rejected_id, []),
    ]
    assert entries(gateway)[1].reason.endswith("Revisado con el cliente")
    assert {e.args_masked["texto"] for e in entries(gateway)} == {"factura"}


@pytest.mark.parametrize("decide", ["approve", "reject"])
async def test_self_decision_is_refused_without_a_new_entry(gateway: Gateway, decide: str) -> None:
    """Amenaza PA-03: quien creó la solicitud no puede resolverla. No hay decisión que
    registrar: la solicitud sigue pendiente y la traza no agrega ninguna entrada."""
    approval_id = await pending(gateway)
    before = entries(gateway)

    with pytest.raises(SelfDecision):
        await getattr(gateway, decide)(approval_id, AGENT, "Me la apruebo yo")

    assert gateway.approvals.get(approval_id).status == "pendiente"
    assert entries(gateway) == before
    assert [entry.decision for entry in before] == ["pendiente"]


async def test_unknown_agent_is_recorded_with_a_placeholder(gateway: Gateway) -> None:
    await gateway.handle_call(None, "crm.buscar", {})
    [entry] = entries(gateway)
    assert (entry.agent_id, entry.decision) == (UNKNOWN_AGENT, "bloqueada")


async def test_trace_has_no_sensitive_data_in_clear(gateway: Gateway) -> None:
    """Criterio de seguridad de #18: un RUT, correo o teléfono no aparece en la traza."""
    await gateway.handle_call(AGENT, "crm.buscar", {"texto": f"{RUT} {EMAIL} {PHONE}"})
    approval_id = await pending(gateway)
    await gateway.reject(approval_id, "supervisor1", f"Llamar a {EMAIL} o al {PHONE}")

    dump = json.dumps([dict(row) for row in raw_rows(gateway.audit_log.conn)], ensure_ascii=False)
    assert all(value not in dump for value in (RUT, EMAIL, PHONE))


def test_every_decision_is_covered_by_a_case() -> None:
    """RS-AUD-01: hay al menos un caso por cada decisión posible."""
    covered = {decision for case in CASES for decision, _ in case.expected}
    assert covered == set(DECISIONS)
