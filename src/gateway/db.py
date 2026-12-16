"""Base de datos local del gateway: SQLite en ``data/gateway.db`` (ADR-004).

Guarda el estado que cambia con cada acción: por ahora, la cola de aprobaciones (#39). La
traza encadenada (#47) y la bóveda de tokens (#46) agregan sus tablas aquí. Los datos de
negocio no se guardan: Odoo es la fuente de verdad y el gateway solo guarda referencias.
"""

import sqlite3
from pathlib import Path

DEFAULT_DB_PATH = Path("data/gateway.db")

# Estados de una solicitud de aprobación (ver gateway.approvals).
APPROVAL_STATUSES = ("pendiente", "aprobada", "rechazada", "expirada", "ejecutada", "fallida")

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS approvals (
    id               TEXT PRIMARY KEY,           -- UUID
    created_at       TEXT NOT NULL,              -- ISO 8601 en UTC
    agent_id         TEXT NOT NULL,
    tool             TEXT NOT NULL,              -- nombre con prefijo: facturacion.validar_factura
    args_masked      TEXT NOT NULL,              -- JSON, con los datos sensibles enmascarados
    justification    TEXT,
    risk             TEXT NOT NULL CHECK (risk IN ('bajo', 'medio', 'alto')),
    odoo_refs        TEXT NOT NULL DEFAULT '[]', -- JSON: ["account.move:57"]
    status           TEXT NOT NULL DEFAULT 'pendiente'
                     CHECK (status IN ({", ".join(f"'{s}'" for s in APPROVAL_STATUSES)})),
    decided_by       TEXT,
    decided_at       TEXT,
    decision_comment TEXT,
    result           TEXT,                       -- JSON: resultado o error de la ejecución
    expires_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS approvals_status ON approvals (status, created_at);
"""


def connect(path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Abre la base (la crea con su esquema si no existe) y la deja lista para usar.

    ``":memory:"`` crea una base en memoria, útil en las pruebas. La conexión trabaja en modo
    *autocommit*: cada operación de escritura es atómica por sí misma o abre su transacción.
    """
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # WAL permite leer mientras otro proceso (el CLI de supervisores) escribe.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    # SQLite no aplica las claves foráneas por defecto: se activan en cada conexión, fuera de
    # una transacción (el modo autocommit lo garantiza). Ej.: audit_log.approval_id (#107).
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn
