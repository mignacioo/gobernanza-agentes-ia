"""Cola de aprobaciones: solicitudes de acciones de riesgo alto y su ciclo de vida (#39).

Cuando una acción es de riesgo alto, el gateway no la ejecuta: crea una solicitud que un
supervisor aprueba o rechaza (#40, #41). Las transiciones válidas son::

    pendiente ─┬─> aprobada ─┬─> ejecutada
               │             └─> fallida
               ├─> rechazada
               └─> expirada   (si nadie decide antes de expires_at; por defecto, 24 h)

Cada decisión es un ``UPDATE`` condicionado al estado ``pendiente``: si dos supervisores (o el
CLI y el panel) deciden a la vez, solo uno gana y el otro recibe ``InvalidTransition``. Así una
acción no se aprueba dos veces ni se aprueba una solicitud rechazada o expirada. Tampoco la
resuelve quien la pidió: si ``user`` coincide con ``agent_id`` se rechaza (``SelfDecision``).

Los argumentos se reciben y se guardan **enmascarados** (``args_masked``); el desenmascarado
ocurre solo al ejecutar (#46).
"""

import builtins
import json
import sqlite3
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from gateway.policy import Risk

DEFAULT_TTL = timedelta(hours=24)

PENDING = "pendiente"
APPROVED = "aprobada"
REJECTED = "rechazada"
EXPIRED = "expirada"
EXECUTED = "ejecutada"
FAILED = "fallida"


class ApprovalError(Exception):
    """Error de la cola de aprobaciones; el mensaje está pensado para el supervisor."""


class ApprovalNotFound(ApprovalError):
    """No existe una solicitud con ese id."""


class InvalidTransition(ApprovalError):
    """La solicitud no está en un estado que permita la operación."""


class SelfDecision(ApprovalError):
    """Quien decide es quien pidió la acción (separación de funciones, amenaza PA-03)."""


@dataclass(frozen=True)
class Approval:
    """Una solicitud de aprobación, tal como está guardada."""

    id: str
    created_at: datetime
    agent_id: str
    tool: str
    args_masked: dict[str, Any]
    justification: str | None
    risk: Risk
    odoo_refs: list[str]
    status: str
    decided_by: str | None
    decided_at: datetime | None
    decision_comment: str | None
    result: Any
    expires_at: datetime

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Approval":
        return cls(
            id=row["id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            agent_id=row["agent_id"],
            tool=row["tool"],
            args_masked=json.loads(row["args_masked"]),
            justification=row["justification"],
            risk=Risk(row["risk"]),
            odoo_refs=json.loads(row["odoo_refs"]),
            status=row["status"],
            decided_by=row["decided_by"],
            decided_at=_parse(row["decided_at"]),
            decision_comment=row["decision_comment"],
            result=json.loads(row["result"]) if row["result"] is not None else None,
            expires_at=datetime.fromisoformat(row["expires_at"]),
        )


class ApprovalQueue:
    """Operaciones sobre la tabla ``approvals`` de :mod:`gateway.db`.

    ``clock`` permite fijar la hora en las pruebas; ``ttl`` es el plazo para decidir.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        ttl: timedelta = DEFAULT_TTL,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.conn = conn
        self.ttl = ttl
        self.clock = clock

    def create(
        self,
        *,
        agent_id: str,
        tool: str,
        args_masked: dict[str, Any],
        risk: Risk,
        justification: str | None = None,
        odoo_refs: Sequence[str] = (),
    ) -> Approval:
        """Registra una solicitud pendiente y la devuelve con su id."""
        now = self.clock()
        approval_id = str(uuid.uuid4())
        self.conn.execute(
            "INSERT INTO approvals (id, created_at, agent_id, tool, args_masked, justification,"
            " risk, odoo_refs, status, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                approval_id,
                _iso(now),
                agent_id,
                tool,
                json.dumps(args_masked, ensure_ascii=False),
                justification,
                Risk(risk).value,
                json.dumps(list(odoo_refs)),
                PENDING,
                _iso(now + self.ttl),
            ),
        )
        return self.get(approval_id)

    def get(self, approval_id: str) -> Approval:
        """La solicitud con ese id (si su plazo venció, ya aparece como expirada)."""
        self.expire_overdue()
        row = self.conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        if row is None:
            raise ApprovalNotFound(f"No existe una solicitud con id {approval_id}.")
        return Approval.from_row(row)

    def approve(self, approval_id: str, user: str, comment: str | None = None) -> Approval:
        """pendiente → aprobada. La ejecución la hace después el gateway (#40)."""
        return self._decide(approval_id, APPROVED, user, comment)

    def reject(self, approval_id: str, user: str, comment: str | None = None) -> Approval:
        """pendiente → rechazada. La acción no se ejecuta."""
        return self._decide(approval_id, REJECTED, user, comment)

    def mark_executed(self, approval_id: str, result: Any) -> Approval:
        """aprobada → ejecutada, con el resultado que devolvió el servidor MCP."""
        return self._finish(approval_id, EXECUTED, result)

    def mark_failed(self, approval_id: str, error: Any) -> Approval:
        """aprobada → fallida, con el error de la ejecución."""
        return self._finish(approval_id, FAILED, error)

    def expire_overdue(self) -> int:
        """pendiente → expirada para las solicitudes cuyo plazo venció. Devuelve cuántas."""
        cursor = self.conn.execute(
            "UPDATE approvals SET status = ?, decided_at = expires_at"
            " WHERE status = ? AND expires_at <= ?",
            (EXPIRED, PENDING, _iso(self.clock())),
        )
        return cursor.rowcount

    def list(self, status: str | None = None) -> builtins.list[Approval]:
        """Solicitudes, de la más antigua a la más nueva; ``status`` filtra por estado."""
        self.expire_overdue()
        if status is None:
            rows = self.conn.execute("SELECT * FROM approvals ORDER BY created_at, id")
        else:
            rows = self.conn.execute(
                "SELECT * FROM approvals WHERE status = ? ORDER BY created_at, id", (status,)
            )
        return [Approval.from_row(row) for row in rows]

    def _decide(self, approval_id: str, status: str, user: str, comment: str | None) -> Approval:
        if not user or not user.strip():
            raise ApprovalError("Indica quién toma la decisión.")
        if user.strip() == self.get(approval_id).agent_id:
            # Separación de funciones (amenaza PA-03): quien pidió la acción no la resuelve.
            raise SelfDecision("Quien creó la solicitud no puede resolverla.")
        cursor = self.conn.execute(
            "UPDATE approvals SET status = ?, decided_by = ?, decided_at = ?,"
            " decision_comment = ? WHERE id = ? AND status = ?",
            (status, user.strip(), _iso(self.clock()), comment, approval_id, PENDING),
        )
        if cursor.rowcount == 0:
            current = self.get(approval_id)
            action = "aprobar" if status == APPROVED else "rechazar"
            raise InvalidTransition(
                f"La solicitud {approval_id} está {current.status}; no se puede {action}."
            )
        return self.get(approval_id)

    def _finish(self, approval_id: str, status: str, result: Any) -> Approval:
        cursor = self.conn.execute(
            "UPDATE approvals SET status = ?, result = ? WHERE id = ? AND status = ?",
            (status, json.dumps(result, ensure_ascii=False), approval_id, APPROVED),
        )
        if cursor.rowcount == 0:
            current = self.get(approval_id)
            raise InvalidTransition(
                f"La solicitud {approval_id} está {current.status}; solo una solicitud "
                f"aprobada puede quedar {status}."
            )
        return self.get(approval_id)


def _iso(moment: datetime) -> str:
    """Fecha en UTC con formato fijo, para que se pueda comparar como texto en SQLite."""
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


if __name__ == "__main__":
    # ``uv run python -m gateway.approvals list``: el CLI de supervisores (#41).
    from gateway.approvals_cli import main

    raise SystemExit(main())
