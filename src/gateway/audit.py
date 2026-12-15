"""Traza de auditoría encadenada con hash, de solo inserción (#47, RS-AUD-01, RS-AUD-02).

Cada decisión del gateway (``permitida``, ``bloqueada``, ``pendiente``, ``aprobada``,
``rechazada``, ``ejecutada``, ``fallida``) se agrega como una fila de ``audit_log`` en
``data/gateway.db`` (ADR-004). ``AuditLog.append`` es el **único** punto de escritura.

Encadenamiento: cada fila guarda el ``hash`` de la anterior en ``prev_hash`` (la primera usa
``GENESIS_HASH``, 64 ceros) y su propio hash::

    hash = SHA-256(prev_hash + JSON canónico de la fila sin hash)

El JSON canónico tiene las claves ordenadas, sin espacios y en UTF-8, y usa los valores tal
como quedan guardados (``args_masked`` y ``odoo_refs`` son texto JSON canónico). Así, la
verificación de integridad (#49) recalcula cada hash con ``row_hash`` directamente sobre las
filas de la base, y una alteración que eluda los *triggers* rompe la cadena (DB-02).

Protecciones:

- *Triggers* que rechazan ``UPDATE`` y ``DELETE`` (DB-01).
- ``prev_hash`` y ``hash`` únicos: dos entradas no pueden colgar de la misma anterior.
- Cada inserción es una transacción ``IMMEDIATE`` (bloqueo de escritura) más un candado del
  proceso: la lectura del último hash y la inserción no se intercalan con otra (DB-06).
- Antes de guardar, los argumentos y el motivo pasan por el detector de datos sensibles (#44):
  lo que se detecte se reemplaza por ``[rut]``, ``[email]``, ``[phone]`` o ``[address]``
  (RS-AUD-02). Cuando llegue el enmascaramiento con tokens (#46), los argumentos ya vendrán
  enmascarados y esto queda como defensa en profundidad.
"""

import hashlib
import json
import re
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from gateway.masking.detectors import SensitiveDataDetector
from gateway.policy import Risk

GENESIS_HASH = "0" * 64

# Decisiones que registra la traza (columna ``decision``).
DECISIONS = ("permitida", "bloqueada", "pendiente", "aprobada", "rechazada", "ejecutada", "fallida")

# Entradas por página de la consulta (#48): por defecto y como máximo.
DEFAULT_LIMIT = 100
MAX_LIMIT = 1000

# Columnas en el orden de la tabla. Todas, menos ``hash``, entran en el cálculo del hash.
COLUMNS = (
    "seq",
    "ts",
    "agent_id",
    "tool",
    "args_masked",
    "odoo_refs",
    "risk",
    "decision",
    "reason",
    "approver",
    "approval_id",
    "prev_hash",
    "hash",
)

AUDIT_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS audit_log (
    seq         INTEGER PRIMARY KEY,             -- 1, 2, 3... sin huecos
    ts          TEXT NOT NULL,                   -- ISO 8601 en UTC
    agent_id    TEXT NOT NULL,
    tool        TEXT NOT NULL,
    args_masked TEXT NOT NULL,                   -- JSON canónico, sin datos sensibles en claro
    odoo_refs   TEXT NOT NULL,                   -- JSON canónico: ["crm.lead:44"]
    risk        TEXT NOT NULL CHECK (risk IN ('bajo', 'medio', 'alto')),
    decision    TEXT NOT NULL
                CHECK (decision IN ({", ".join(f"'{d}'" for d in DECISIONS)})),
    reason      TEXT NOT NULL,
    approver    TEXT,
    approval_id TEXT REFERENCES approvals (id),
    prev_hash   TEXT NOT NULL UNIQUE,
    hash        TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS audit_log_ts ON audit_log (ts);
CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log es de solo inserción: no se puede modificar');
END;
CREATE TRIGGER IF NOT EXISTS audit_log_no_delete BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log es de solo inserción: no se puede borrar');
END;
"""

INSERT = (
    "INSERT INTO audit_log (seq, ts, agent_id, tool, args_masked, odoo_refs, risk, decision,"
    " reason, approver, approval_id, prev_hash, hash) VALUES (:seq, :ts, :agent_id, :tool,"
    " :args_masked, :odoo_refs, :risk, :decision, :reason, :approver, :approval_id,"
    " :prev_hash, :hash)"
)

# Filtro de la consulta (#48): texto fijo y parámetros; un parámetro ``NULL`` no filtra.
QUERY_WHERE = (
    "FROM audit_log WHERE (:since IS NULL OR ts >= :since)"
    " AND (:until IS NULL OR ts < :until)"
    " AND (:agent_id IS NULL OR agent_id = :agent_id)"
    " AND (:tool IS NULL OR tool = :tool)"
    " AND (:decision IS NULL OR decision = :decision)"
)

# Una referencia a Odoo es "modelo:id" (``crm.lead:44``); cualquier otra cosa se descarta.
ODOO_REF = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*:\d+$")


def canonical_json(value: Any) -> str:
    """JSON con claves ordenadas, sin espacios y sin escapar caracteres no ASCII."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_hash(prev_hash: str, fields: Mapping[str, Any]) -> str:
    """``SHA-256(prev_hash + JSON canónico de fields)`` en hexadecimal."""
    data = prev_hash + canonical_json(dict(fields))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def row_hash(row: Mapping[str, Any]) -> str:
    """Hash que corresponde a una fila guardada (con sus valores tal como están en la base).

    Lo usa la verificación de integridad (#49): una fila es válida si ``row_hash(fila)`` es
    igual a su ``hash`` y su ``prev_hash`` es el ``hash`` de la fila anterior.
    """
    fields = {name: row[name] for name in COLUMNS if name != "hash"}
    return compute_hash(row["prev_hash"], fields)


def extract_odoo_refs(data: Any) -> list[str]:
    """Las referencias ``odoo_refs`` de la respuesta de una herramienta, si las trae."""
    if not isinstance(data, Mapping):
        return []
    refs = data.get("odoo_refs")
    if not isinstance(refs, list):
        return []
    return [ref for ref in refs if isinstance(ref, str) and ODOO_REF.match(ref)]


def redact(data: Any, detector: SensitiveDataDetector) -> Any:
    """Copia de ``data`` con cada dato sensible detectado reemplazado por ``[tipo]``."""
    data = json.loads(json.dumps(data, ensure_ascii=False, default=str))
    by_path: dict[tuple, list] = {}
    for finding in detector.find_in_data(data):
        by_path.setdefault(finding.path, []).append(finding)
    for path, findings in by_path.items():
        value = _get(data, path)
        if isinstance(value, str):
            # De atrás hacia adelante, para que las posiciones sigan valiendo.
            for finding in sorted(findings, key=lambda f: f.start, reverse=True):
                value = f"{value[: finding.start]}[{finding.kind}]{value[finding.end :]}"
        else:
            value = f"[{findings[0].kind}]"
        data = _set(data, path, value)
    return data


def _get(data: Any, path: tuple) -> Any:
    for key in path:
        data = data[key]
    return data


def _set(data: Any, path: tuple, value: Any) -> Any:
    if not path:
        return value
    _get(data, path[:-1])[path[-1]] = value
    return data


@dataclass(frozen=True)
class AuditEvent:
    """Lo que el gateway quiere registrar; ``append`` completa fecha, secuencia y hashes."""

    agent_id: str
    tool: str
    decision: str
    risk: Risk
    reason: str
    args_masked: Mapping[str, Any] = field(default_factory=dict)
    odoo_refs: Sequence[str] = ()
    approver: str | None = None
    approval_id: str | None = None


@dataclass(frozen=True)
class AuditEntry:
    """Una fila de ``audit_log``, con los campos JSON ya leídos."""

    seq: int
    ts: datetime
    agent_id: str
    tool: str
    args_masked: dict[str, Any]
    odoo_refs: list[str]
    risk: Risk
    decision: str
    reason: str
    approver: str | None
    approval_id: str | None
    prev_hash: str
    hash: str

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "AuditEntry":
        return cls(
            seq=row["seq"],
            ts=datetime.fromisoformat(row["ts"]),
            agent_id=row["agent_id"],
            tool=row["tool"],
            args_masked=json.loads(row["args_masked"]),
            odoo_refs=json.loads(row["odoo_refs"]),
            risk=Risk(row["risk"]),
            decision=row["decision"],
            reason=row["reason"],
            approver=row["approver"],
            approval_id=row["approval_id"],
            prev_hash=row["prev_hash"],
            hash=row["hash"],
        )


class AuditLog:
    """Traza encadenada sobre una conexión de ``gateway.db.connect``."""

    def __init__(
        self, conn: sqlite3.Connection, detector: SensitiveDataDetector | None = None
    ) -> None:
        self.conn = conn
        self.detector = detector
        self._lock = threading.Lock()
        conn.executescript(AUDIT_SCHEMA)

    def append(self, event: AuditEvent) -> AuditEntry:
        """Agrega la entrada al final de la cadena, en una transacción atómica."""
        if event.decision not in DECISIONS:
            raise ValueError(f"decisión desconocida: {event.decision}")
        args: Any = dict(event.args_masked)
        reason = event.reason
        if self.detector is not None:
            args = redact(args, self.detector)
            reason = redact(reason, self.detector)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                last = self.conn.execute(
                    "SELECT seq, hash FROM audit_log ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                seq, prev_hash = (last["seq"] + 1, last["hash"]) if last else (1, GENESIS_HASH)
                row: dict[str, Any] = {
                    "seq": seq,
                    "ts": datetime.now(UTC).isoformat(timespec="microseconds"),
                    "agent_id": event.agent_id,
                    "tool": event.tool,
                    "args_masked": canonical_json(args),
                    "odoo_refs": canonical_json(list(event.odoo_refs)),
                    "risk": str(event.risk),
                    "decision": event.decision,
                    "reason": reason,
                    "approver": event.approver,
                    "approval_id": event.approval_id,
                    "prev_hash": prev_hash,
                }
                row["hash"] = row_hash(row)
                self.conn.execute(INSERT, row)
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
        return AuditEntry.from_row(row)

    def entries(self) -> list[AuditEntry]:
        """Todas las entradas en orden. Para filtrar y paginar, ``query`` (#48)."""
        rows = self.conn.execute("SELECT * FROM audit_log ORDER BY seq").fetchall()
        return [AuditEntry.from_row(row) for row in rows]

    def query(
        self, filters: "AuditFilter | None" = None, *, limit: int = DEFAULT_LIMIT, offset: int = 0
    ) -> "AuditPage":
        """Entradas que cumplen ``filters``, de la más reciente a la más antigua (#48).

        Devuelve una página de hasta ``limit`` entradas a partir de ``offset`` y el total de
        entradas que cumplen el filtro. Solo lee: la traza no se modifica.
        """
        if not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"el límite debe estar entre 1 y {MAX_LIMIT}")
        if offset < 0:
            raise ValueError("el desplazamiento no puede ser negativo")
        params = (filters or AuditFilter()).params()
        total = self.conn.execute(f"SELECT COUNT(*) {QUERY_WHERE}", params).fetchone()[0]
        rows = self.conn.execute(
            f"SELECT * {QUERY_WHERE} ORDER BY seq DESC LIMIT :limit OFFSET :offset",
            params | {"limit": limit, "offset": offset},
        ).fetchall()
        return AuditPage([AuditEntry.from_row(row) for row in rows], total, limit, offset)


# --- Consulta de la traza (#48) ----------------------------------------------------------
#
# La usan la API (``GET /api/audit``), el CLI (``python -m gateway.audit list``) y la vista
# del panel (#52). Devuelven los valores tal como están guardados: los argumentos ya están
# redactados (RS-AUD-02) y nada se desenmascara.


def _utc_text(moment: datetime) -> str:
    """El instante en el formato de la columna ``ts``; sin zona horaria se asume UTC."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def parse_moment(text: str, *, end: bool = False) -> datetime:
    """Lee ``AAAA-MM-DD`` o una fecha y hora ISO 8601 (sin zona horaria, en UTC).

    Con ``end=True`` devuelve el límite **exclusivo** de un filtro «hasta» que incluye lo
    indicado: el día siguiente para una fecha y un microsegundo después para una fecha y hora.
    """
    text = text.strip()
    try:
        day = date.fromisoformat(text)
    except ValueError:
        day = None
    if day is not None and len(text) == 10:
        moment = datetime(day.year, day.month, day.day, tzinfo=UTC)
        return moment + timedelta(days=1) if end else moment
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(
            f"fecha inválida: {text!r} (usa AAAA-MM-DD o AAAA-MM-DDTHH:MM:SS)"
        ) from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment + timedelta(microseconds=1) if end else moment


@dataclass(frozen=True)
class AuditFilter:
    """Filtro de la traza. ``since`` es inclusivo y ``until`` exclusivo; ``None`` no filtra."""

    since: datetime | None = None
    until: datetime | None = None
    agent_id: str | None = None
    tool: str | None = None
    decision: str | None = None

    def __post_init__(self) -> None:
        if self.decision is not None and self.decision not in DECISIONS:
            raise ValueError(
                f"decisión desconocida: {self.decision} (usa una de: {', '.join(DECISIONS)})"
            )

    @classmethod
    def from_text(
        cls,
        desde: str | None = None,
        hasta: str | None = None,
        agente: str | None = None,
        herramienta: str | None = None,
        decision: str | None = None,
    ) -> "AuditFilter":
        """Filtro a partir de los parámetros de la API y del CLI; ``hasta`` incluye lo indicado.

        Lanza ``ValueError`` si una fecha o la decisión no son válidas.
        """
        return cls(
            since=parse_moment(desde) if desde else None,
            until=parse_moment(hasta, end=True) if hasta else None,
            agent_id=agente or None,
            tool=herramienta or None,
            decision=decision or None,
        )

    def params(self) -> dict[str, Any]:
        """Parámetros de ``QUERY_WHERE``; ``None`` desactiva esa condición."""
        return {
            "since": _utc_text(self.since) if self.since else None,
            "until": _utc_text(self.until) if self.until else None,
            "agent_id": self.agent_id,
            "tool": self.tool,
            "decision": self.decision,
        }


@dataclass(frozen=True)
class AuditPage:
    """Una página de la consulta: sus entradas y el total que cumple el filtro."""

    entries: list[AuditEntry]
    total: int
    limit: int
    offset: int


def entry_view(entry: AuditEntry) -> dict[str, Any]:
    """Vista de una entrada para el auditor (API, CLI y panel), con los valores guardados."""
    return {
        "seq": entry.seq,
        "fecha": entry.ts.isoformat(),
        "agente": entry.agent_id,
        "herramienta": entry.tool,
        "argumentos": entry.args_masked,
        "registros_odoo": entry.odoo_refs,
        "riesgo": str(entry.risk),
        "decision": entry.decision,
        "motivo": entry.reason,
        "aprobador": entry.approver,
        "solicitud_id": entry.approval_id,
        "hash_anterior": entry.prev_hash,
        "hash": entry.hash,
    }


def page_view(page: AuditPage) -> dict[str, Any]:
    """Respuesta de ``GET /api/audit`` (y de ``list --json``)."""
    return {
        "total": page.total,
        "limite": page.limit,
        "offset": page.offset,
        "entradas": [entry_view(entry) for entry in page.entries],
    }


if __name__ == "__main__":
    # ``uv run python -m gateway.audit list``: consulta de la traza para auditores (#48).
    from gateway.audit_cli import main

    raise SystemExit(main())
