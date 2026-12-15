"""Pruebas de la cola de aprobaciones (#39): todas las transiciones y la doble decisión.

Usan una base SQLite temporal y un reloj fijo que la prueba adelanta; no necesitan Odoo.
"""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from gateway.approvals import (
    APPROVED,
    EXECUTED,
    EXPIRED,
    FAILED,
    PENDING,
    REJECTED,
    ApprovalError,
    ApprovalNotFound,
    ApprovalQueue,
    InvalidTransition,
    SelfDecision,
)
from gateway.db import connect
from gateway.policy import Risk
from gateway.settings import GatewaySettings

START = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    return connect(tmp_path / "gateway.db")


@pytest.fixture
def queue(conn: sqlite3.Connection, clock: Clock) -> ApprovalQueue:
    return ApprovalQueue(conn, clock=clock)


def new_request(queue: ApprovalQueue, **overrides):
    values = {
        "agent_id": "agente-comercial",
        "tool": "facturacion.validar_factura",
        "args_masked": {"factura_id": 20, "cliente": "[CLIENTE_1]"},
        "risk": Risk.ALTO,
        "justification": "El cliente pidió la factura.",
        "odoo_refs": ["account.move:20"],
    }
    return queue.create(**(values | overrides))


# --- Base de datos ---------------------------------------------------------------------


def test_connect_creates_file_and_schema(tmp_path: Path) -> None:
    path = tmp_path / "nueva" / "gateway.db"
    conn = connect(path)
    assert path.exists()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    connect(path)  # abrirla de nuevo no falla ni borra nada


def test_schema_rejects_unknown_status_and_risk(
    conn: sqlite3.Connection, queue: ApprovalQueue
) -> None:
    approval = new_request(queue)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE approvals SET status = 'borrada' WHERE id = ?", (approval.id,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE approvals SET risk = 'critico' WHERE id = ?", (approval.id,))


def test_settings_default_to_data_dir() -> None:
    settings = GatewaySettings()
    assert settings.db_path == Path("data/gateway.db")
    assert settings.approval_ttl_hours == 24


# --- Creación y consulta ---------------------------------------------------------------


def test_create_stores_pending_request(queue: ApprovalQueue) -> None:
    approval = new_request(queue)
    assert approval.status == PENDING
    assert approval.risk is Risk.ALTO
    assert approval.args_masked == {"factura_id": 20, "cliente": "[CLIENTE_1]"}
    assert approval.odoo_refs == ["account.move:20"]
    assert approval.created_at == START
    assert approval.expires_at == START + timedelta(hours=24)
    assert approval.decided_by is approval.decided_at is approval.result is None
    assert queue.get(approval.id) == approval


def test_ids_are_unique_uuids(queue: ApprovalQueue) -> None:
    ids = {new_request(queue).id for _ in range(5)}
    assert len(ids) == 5
    assert all(len(i) == 36 for i in ids)


def test_get_unknown_id(queue: ApprovalQueue) -> None:
    with pytest.raises(ApprovalNotFound, match="No existe una solicitud con id x"):
        queue.get("x")


def test_list_is_empty_without_requests(queue: ApprovalQueue) -> None:
    """Escenario 3 de #15: sin pendientes, la cola está vacía."""
    assert queue.list(PENDING) == []
    assert queue.list() == []


def test_list_filters_by_status_oldest_first(queue: ApprovalQueue, clock: Clock) -> None:
    first = new_request(queue)
    clock.advance(minutes=1)
    second = new_request(queue)
    clock.advance(minutes=1)
    third = new_request(queue)
    queue.reject(second.id, "supervisora")
    assert [a.id for a in queue.list()] == [first.id, second.id, third.id]
    assert [a.id for a in queue.list(PENDING)] == [first.id, third.id]
    assert [a.id for a in queue.list(REJECTED)] == [second.id]


# --- Transiciones válidas --------------------------------------------------------------


def test_approve_then_executed(queue: ApprovalQueue, clock: Clock) -> None:
    approval = new_request(queue)
    clock.advance(minutes=5)
    approved = queue.approve(approval.id, " supervisora ", "Revisado con el cliente.")
    assert approved.status == APPROVED
    assert approved.decided_by == "supervisora"
    assert approved.decided_at == START + timedelta(minutes=5)
    assert approved.decision_comment == "Revisado con el cliente."

    executed = queue.mark_executed(approval.id, {"numero": "FAC 000009"})
    assert executed.status == EXECUTED
    assert executed.result == {"numero": "FAC 000009"}
    assert executed.decided_by == "supervisora"  # la decisión no se pierde


def test_approve_then_failed(queue: ApprovalQueue) -> None:
    approval = new_request(queue)
    queue.approve(approval.id, "supervisora")
    failed = queue.mark_failed(approval.id, "Odoo no pudo validar la factura 20.")
    assert failed.status == FAILED
    assert failed.result == "Odoo no pudo validar la factura 20."


def test_reject(queue: ApprovalQueue) -> None:
    approval = new_request(queue)
    rejected = queue.reject(approval.id, "supervisora", "Falta la orden de compra.")
    assert rejected.status == REJECTED
    assert rejected.decision_comment == "Falta la orden de compra."
    assert rejected.result is None


def test_pending_expires_after_ttl(queue: ApprovalQueue, clock: Clock) -> None:
    approval = new_request(queue)
    clock.advance(hours=23, minutes=59)
    assert queue.get(approval.id).status == PENDING
    clock.advance(minutes=1)
    expired = queue.get(approval.id)
    assert expired.status == EXPIRED
    assert expired.decided_at == approval.expires_at
    assert expired.decided_by is None


def test_custom_ttl(conn: sqlite3.Connection, clock: Clock) -> None:
    queue = ApprovalQueue(conn, ttl=timedelta(minutes=30), clock=clock)
    approval = new_request(queue)
    clock.advance(minutes=30)
    assert queue.expire_overdue() == 1
    assert queue.get(approval.id).status == EXPIRED


# --- Transiciones inválidas ------------------------------------------------------------


@pytest.mark.parametrize("decide", ["approve", "reject"])
def test_cannot_decide_twice(queue: ApprovalQueue, decide: str) -> None:
    """Criterio de seguridad de #15: una acción resuelta no se aprueba de nuevo."""
    approval = new_request(queue)
    getattr(queue, decide)(approval.id, "supervisora")
    status = queue.get(approval.id).status
    with pytest.raises(InvalidTransition, match=f"está {status}; no se puede aprobar"):
        queue.approve(approval.id, "otro supervisor")
    with pytest.raises(InvalidTransition, match=f"está {status}; no se puede rechazar"):
        queue.reject(approval.id, "otro supervisor")
    assert queue.get(approval.id).decided_by == "supervisora"


def test_cannot_approve_rejected(queue: ApprovalQueue) -> None:
    """Criterio de #39."""
    approval = new_request(queue)
    queue.reject(approval.id, "supervisora")
    with pytest.raises(InvalidTransition, match="está rechazada; no se puede aprobar"):
        queue.approve(approval.id, "supervisora")
    assert queue.get(approval.id).status == REJECTED


def test_cannot_approve_expired(queue: ApprovalQueue, clock: Clock) -> None:
    """Criterio de #39: aunque nadie haya consultado la cola, al vencer ya no se aprueba."""
    approval = new_request(queue)
    clock.advance(hours=25)
    with pytest.raises(InvalidTransition, match="está expirada; no se puede aprobar"):
        queue.approve(approval.id, "supervisora")
    assert queue.get(approval.id).status == EXPIRED


def test_cannot_decide_unknown(queue: ApprovalQueue) -> None:
    with pytest.raises(ApprovalNotFound):
        queue.approve("no-existe", "supervisora")


@pytest.mark.parametrize("user", ["", "   "])
def test_decision_requires_user(queue: ApprovalQueue, user: str) -> None:
    approval = new_request(queue)
    with pytest.raises(ApprovalError, match="Indica quién"):
        queue.approve(approval.id, user)
    assert queue.get(approval.id).status == PENDING


@pytest.mark.parametrize("decide", ["approve", "reject"])
def test_requester_cannot_decide(queue: ApprovalQueue, decide: str) -> None:
    """PA-03 / PS-05: quien creó la solicitud no la resuelve (separación de funciones)."""
    approval = new_request(queue)
    with pytest.raises(SelfDecision):
        getattr(queue, decide)(approval.id, " agente-comercial ")
    assert queue.get(approval.id).status == PENDING


@pytest.mark.parametrize("finish", ["mark_executed", "mark_failed"])
def test_only_approved_can_finish(queue: ApprovalQueue, clock: Clock, finish: str) -> None:
    pending = new_request(queue)
    rejected = new_request(queue)
    queue.reject(rejected.id, "supervisora")
    executed = new_request(queue)
    queue.approve(executed.id, "supervisora")
    queue.mark_executed(executed.id, {})
    for approval in (pending, rejected, executed):
        before = queue.get(approval.id).status
        with pytest.raises(InvalidTransition, match="solo una solicitud aprobada"):
            getattr(queue, finish)(approval.id, {})
        assert queue.get(approval.id).status == before


def test_second_connection_sees_decision(tmp_path: Path, clock: Clock) -> None:
    """El gateway y el CLI de supervisores (#41) usan conexiones distintas al mismo archivo:
    la decisión de uno bloquea la del otro."""
    path = tmp_path / "gateway.db"
    gateway = ApprovalQueue(connect(path), clock=clock)
    cli = ApprovalQueue(connect(path), clock=clock)
    approval = new_request(gateway)
    cli.approve(approval.id, "supervisora")
    assert gateway.get(approval.id).status == APPROVED
    with pytest.raises(InvalidTransition):
        gateway.reject(approval.id, "otro supervisor")
