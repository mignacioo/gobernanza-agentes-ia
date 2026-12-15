"""Pruebas de manipulación de la traza de auditoría (#49, historia #19; RS-AUD-01, DB-01, DB-02).

Simulan a un atacante con acceso al archivo SQLite: trabaja sobre una copia de la base, quita
los *triggers* de solo inserción y modifica, borra, inserta o reordena filas. La verificación
(``verify_chain``) debe detectar cada manipulación e indicar la ``seq`` exacta donde se rompe
la cadena (PU-03). Todo ocurre en bases temporales (``tmp_path``), nunca en ``data/gateway.db``.
"""

import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from gateway.audit import (
    COLUMNS,
    GENESIS_HASH,
    INSERT,
    AuditEvent,
    AuditLog,
    VerificationResult,
    main,
    row_hash,
    verify_chain,
)
from gateway.db import connect
from gateway.policy import Risk

ENTRIES = 5


def event(n: int) -> AuditEvent:
    return AuditEvent(
        agent_id="agente-comercial",
        tool="crm.buscar_clientes",
        decision="permitida",
        risk=Risk.BAJO,
        reason=f"motivo {n}",
        args_masked={"texto": f"consulta {n}"},
        odoo_refs=[f"res.partner:{n}"],
    )


@pytest.fixture
def original(tmp_path: Path) -> Path:
    """Base con una traza íntegra de cinco entradas, escrita por ``AuditLog``."""
    path = tmp_path / "gateway.db"
    conn = connect(path)
    audit = AuditLog(conn)
    for n in range(1, ENTRIES + 1):
        audit.append(event(n))
    conn.close()  # al cerrar, SQLite vuelca el WAL al archivo principal
    return path


@pytest.fixture
def copy(original: Path, tmp_path: Path) -> Path:
    """Copia del archivo, como la que manipularía un atacante."""
    return Path(shutil.copyfile(original, tmp_path / "copia.db"))


@contextmanager
def attacker(path: Path) -> Iterator[sqlite3.Connection]:
    """Conexión directa al archivo, sin los *triggers* de solo inserción."""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("DROP TRIGGER audit_log_no_update")
    conn.execute("DROP TRIGGER audit_log_no_delete")
    try:
        yield conn
    finally:
        conn.close()


def rows(path: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM audit_log ORDER BY seq")]
    finally:
        conn.close()


def rewrite(path: Path, new_rows: list[dict[str, Any]]) -> None:
    """Reescribe la traza entera, como quien edita el archivo con cualquier herramienta.

    Rehace la tabla sin restricciones (``UNIQUE``, ``CHECK``) para poder dejar cualquier
    contenido, incluso filas que compartan ``prev_hash``.
    """
    with attacker(path) as conn:
        conn.execute("DROP TABLE audit_log")
        conn.execute(f"CREATE TABLE audit_log ({', '.join(COLUMNS)})")
        conn.executemany(INSERT, new_rows)


def rehash(row: dict[str, Any]) -> dict[str, Any]:
    """La fila con su propio hash recalculado (un atacante que conoce el algoritmo)."""
    return row | {"hash": row_hash(row)}


def verify(path: Path, anchor: tuple[int, str] | None = None) -> VerificationResult:
    conn = sqlite3.connect(path)
    try:
        return verify_chain(conn, anchor)
    finally:
        conn.close()


# --- Traza íntegra (escenario 1) -----------------------------------------------------------


def test_intact_log_is_confirmed(original: Path) -> None:
    result = verify(original)

    assert result.ok and result.first_broken_seq is None
    assert result.checked == ENTRIES
    assert result.last_hash == rows(original)[-1]["hash"]
    assert "íntegra" in result.detail


def test_works_on_the_gateway_connection(tmp_path: Path) -> None:
    """``verify_chain`` acepta la conexión de ``gateway.db.connect`` (la que usará el panel)."""
    audit = AuditLog(connect(tmp_path / "gateway.db"))
    assert verify_chain(audit.conn).detail == "La traza está vacía."
    audit.append(event(1))
    assert verify_chain(audit.conn).ok


def test_triggers_block_tampering_through_sqlite(copy: Path) -> None:
    """PS-02 (DB-01): sin quitar los *triggers*, ``UPDATE`` y ``DELETE`` fallan."""
    conn = sqlite3.connect(copy, isolation_level=None)
    for statement in (
        "UPDATE audit_log SET decision = 'aprobada' WHERE seq = 3",
        "DELETE FROM audit_log WHERE seq = 3",
    ):
        with pytest.raises(sqlite3.DatabaseError, match="solo inserción"):
            conn.execute(statement)
    conn.close()
    assert verify(copy).ok


def test_tampering_a_copy_does_not_touch_the_original(original: Path, copy: Path) -> None:
    """Prueba de la especificación: copia, sin *triggers*, una fila alterada → su ``seq``."""
    with attacker(copy) as conn:
        conn.execute("UPDATE audit_log SET decision = 'aprobada' WHERE seq = 3")

    assert verify(original).ok
    result = verify(copy)
    assert (result.ok, result.first_broken_seq, result.checked) == (False, 3, 2)


# --- Entrada modificada (escenario 2) ------------------------------------------------------

# Un valor distinto para cada columna de la fila alterada (todas entran en el hash).
CHANGES = {
    "ts": "2026-01-01T00:00:00.000000+00:00",
    "agent_id": "agente-consulta",
    "tool": "facturacion.validar_factura",
    "args_masked": '{"texto":"otra consulta"}',
    "odoo_refs": '["account.move:57"]',
    "risk": "alto",
    "decision": "aprobada",
    "reason": "motivo inventado",
    "approver": "supervisor1",
    "approval_id": "00000000-0000-0000-0000-000000000000",
    "prev_hash": "f" * 64,
    "hash": "e" * 64,
}


def update(column: str) -> str:
    """``UPDATE`` de una columna de la fila ``seq``; ``column`` sale siempre de ``CHANGES``."""
    assert column in CHANGES
    return f"UPDATE audit_log SET {column} = ? WHERE seq = ?"  # noqa: S608 (columna fija)


@pytest.mark.parametrize("column", sorted(CHANGES))
def test_modified_column_is_detected_at_its_seq(copy: Path, column: str) -> None:
    with attacker(copy) as conn:
        conn.execute(update(column), (CHANGES[column], 3))

    result = verify(copy)
    assert (result.ok, result.first_broken_seq) == (False, 3)
    assert result.checked == 2 and result.last_hash == rows(copy)[1]["hash"]


def test_value_that_cannot_be_serialized_counts_as_modified(copy: Path) -> None:
    with attacker(copy) as conn:
        conn.execute("UPDATE audit_log SET ts = X'00ff' WHERE seq = 3")

    result = verify(copy)
    assert (result.ok, result.first_broken_seq) == (False, 3)
    assert "modificada" in result.detail


def test_every_single_row_modification_is_detected(original: Path, tmp_path: Path) -> None:
    """Criterio de #49: el 100 % de las modificaciones de prueba (cada fila × cada columna)."""
    detected = []
    for seq in range(1, ENTRIES + 1):
        for column, value in CHANGES.items():
            path = Path(shutil.copyfile(original, tmp_path / f"m-{seq}-{column}.db"))
            with attacker(path) as conn:
                conn.execute(update(column), (value, seq))
            detected.append(verify(path).first_broken_seq == seq)
    assert len(detected) == ENTRIES * len(CHANGES) and all(detected)


def test_modified_entry_with_recomputed_hash_breaks_the_next_link(copy: Path) -> None:
    """Quien recalcula el hash de la fila alterada rompe el enlace con la siguiente."""
    tampered = rows(copy)
    tampered[2] = rehash(tampered[2] | {"decision": "aprobada"})
    rewrite(copy, tampered)

    result = verify(copy)
    assert (result.ok, result.first_broken_seq) == (False, 4)
    assert "no enlaza" in result.detail and "entrada 3" in result.detail


# --- Entrada eliminada (escenario 3) -------------------------------------------------------


@pytest.mark.parametrize("seq", [1, 3, 4])
def test_deleted_entry_is_detected(copy: Path, seq: int) -> None:
    with attacker(copy) as conn:
        conn.execute("DELETE FROM audit_log WHERE seq = ?", (seq,))

    result = verify(copy)
    assert (result.ok, result.first_broken_seq) == (False, seq)
    assert "Faltan entradas" in result.detail and "borraron" in result.detail


def test_several_deleted_entries_are_reported_as_a_range(copy: Path) -> None:
    with attacker(copy) as conn:
        conn.execute("DELETE FROM audit_log WHERE seq IN (2, 3)")

    result = verify(copy)
    assert (result.ok, result.first_broken_seq) == (False, 2)
    assert "de la 2 a la 3" in result.detail


def test_deleted_entry_with_renumbering_is_detected(copy: Path) -> None:
    """Borrar la 3 y renumerar 4 y 5 para tapar el hueco cambia ``seq``, que va en el hash."""
    tampered = [row for row in rows(copy) if row["seq"] != 3]
    for seq, row in enumerate(tampered, start=1):
        row["seq"] = seq
    rewrite(copy, tampered)

    assert verify(copy).first_broken_seq == 3


def test_deleted_entry_with_relinking_is_detected(copy: Path) -> None:
    """Si la 4 pasa a ser la 3, enlazada con la 2 y con su hash recalculado, la antigua 5 no."""
    tampered = [row for row in rows(copy) if row["seq"] != 3]
    tampered[2] = rehash(tampered[2] | {"seq": 3, "prev_hash": tampered[1]["hash"]})
    tampered[3]["seq"] = 4
    rewrite(copy, tampered)

    result = verify(copy)
    assert (result.ok, result.first_broken_seq) == (False, 4)


def test_deleting_the_tail_needs_an_anchor(copy: Path) -> None:
    """Límite documentado: borrar las últimas entradas deja una cadena coherente. Con el ancla
    anotada en una verificación anterior, se detecta."""
    intact = verify(copy)
    anchor = (intact.checked, intact.last_hash)
    with attacker(copy) as conn:
        conn.execute("DELETE FROM audit_log WHERE seq >= 4")

    assert verify(copy).ok  # sin ancla, la cadena restante es válida
    result = verify(copy, anchor)
    assert (result.ok, result.first_broken_seq) == (False, 4)
    assert "del final" in result.detail


# --- Entrada insertada ---------------------------------------------------------------------


def forged(after: dict[str, Any], seq: int) -> dict[str, Any]:
    """Entrada falsa, bien formada y enlazada con ``after``."""
    row = after | {"seq": seq, "decision": "aprobada", "reason": "aprobación inventada"}
    return rehash(row | {"prev_hash": after["hash"]})


def test_inserted_entry_with_renumbering_is_detected(copy: Path) -> None:
    """Una entrada falsa como 3 (enlazada con la 2): la antigua 3, ahora 4, ya no cuadra."""
    original_rows = rows(copy)
    tampered = [*original_rows[:2], forged(original_rows[1], 3), *original_rows[2:]]
    for seq, row in enumerate(tampered, start=1):
        row["seq"] = seq
    rewrite(copy, tampered)

    result = verify(copy)
    assert (result.ok, result.first_broken_seq) == (False, 4)


def test_inserted_entry_in_a_fork_is_detected(copy: Path) -> None:
    """Una entrada al final que cuelga de la 2 (bifurcación de la cadena)."""
    original_rows = rows(copy)
    rewrite(copy, [*original_rows, forged(original_rows[1], ENTRIES + 1)])

    result = verify(copy)
    assert (result.ok, result.first_broken_seq) == (False, ENTRIES + 1)
    assert "no enlaza" in result.detail


def test_inserted_entry_with_invented_hash_is_detected(copy: Path) -> None:
    original_rows = rows(copy)
    fake = forged(original_rows[-1], ENTRIES + 1) | {"hash": "a" * 64}
    rewrite(copy, [*original_rows, fake])

    assert verify(copy).first_broken_seq == ENTRIES + 1


def test_inserted_entry_before_the_first_is_detected(copy: Path) -> None:
    original_rows = rows(copy)
    first = rehash(original_rows[0] | {"seq": 0, "prev_hash": GENESIS_HASH})
    rewrite(copy, [first, *original_rows])

    result = verify(copy)
    assert (result.ok, result.first_broken_seq) == (False, 0)
    assert "Secuencia inesperada" in result.detail


# --- Entradas reordenadas ------------------------------------------------------------------


def test_swapped_entries_are_detected(copy: Path) -> None:
    original_rows = rows(copy)
    second, third = original_rows[1], original_rows[2]
    tampered = [*original_rows]
    tampered[1], tampered[2] = third | {"seq": 2}, second | {"seq": 3}
    rewrite(copy, tampered)

    assert verify(copy).first_broken_seq == 2


def test_swapped_entries_with_recomputed_hashes_are_detected(copy: Path) -> None:
    original_rows = rows(copy)
    tampered = [*original_rows]
    tampered[1] = rehash(original_rows[2] | {"seq": 2, "prev_hash": original_rows[0]["hash"]})
    tampered[2] = rehash(original_rows[1] | {"seq": 3, "prev_hash": tampered[1]["hash"]})
    rewrite(copy, tampered)

    assert verify(copy).first_broken_seq == 4


def test_fully_recomputed_chain_needs_an_anchor(copy: Path) -> None:
    """Límite documentado: con todos los hashes recalculados desde la 3, solo el ancla lo delata."""
    anchor = (ENTRIES, rows(copy)[-1]["hash"])
    tampered = rows(copy)
    tampered[2]["decision"] = "aprobada"
    for index in range(2, ENTRIES):
        tampered[index] = rehash(tampered[index] | {"prev_hash": tampered[index - 1]["hash"]})
    rewrite(copy, tampered)

    assert verify(copy).ok
    result = verify(copy, anchor)
    assert (result.ok, result.first_broken_seq) == (False, ENTRIES)
    assert "ancla" in result.detail


def test_missing_table_is_not_intact(copy: Path) -> None:
    with attacker(copy) as conn:
        conn.execute("DROP TABLE audit_log")

    result = verify(copy)
    assert not result.ok and result.first_broken_seq is None


# --- Línea de comandos: ``uv run python -m gateway.audit verify`` ---------------------------


def test_cli_confirms_an_intact_log(original: Path) -> None:
    lines: list[str] = []
    assert main(["verify", "--db", str(original)], write=lines.append) == 0
    assert lines[0] == f"Traza íntegra: {ENTRIES} entradas verificadas."
    assert lines[1] == f"Ancla para la próxima verificación: {ENTRIES}:{rows(original)[-1]['hash']}"


def test_cli_reports_the_broken_seq(copy: Path) -> None:
    with attacker(copy) as conn:
        conn.execute("UPDATE audit_log SET reason = 'otro' WHERE seq = 2")

    lines: list[str] = []
    assert main(["verify", "--db", str(copy)], write=lines.append) == 1
    assert lines[0].startswith("TRAZA ALTERADA desde la entrada 2.")
    assert lines[1] == "Entradas confirmadas antes del corte: 1."


def test_cli_accepts_an_anchor(copy: Path) -> None:
    anchor = f"{ENTRIES}:{rows(copy)[-1]['hash']}"
    assert main(["verify", "--db", str(copy), "--ancla", anchor], write=lambda _: None) == 0
    with attacker(copy) as conn:
        conn.execute("DELETE FROM audit_log WHERE seq = ?", (ENTRIES,))
    assert main(["verify", "--db", str(copy), "--ancla", anchor], write=lambda _: None) == 1


def test_cli_rejects_a_malformed_anchor(original: Path) -> None:
    with pytest.raises(SystemExit):
        main(["verify", "--db", str(original), "--ancla", "5:no-es-hash"])


def test_cli_does_not_create_a_missing_database(tmp_path: Path) -> None:
    path = tmp_path / "no-existe.db"
    lines: list[str] = []
    assert main(["verify", "--db", str(path)], write=lines.append) == 2
    assert not path.exists() and lines[0].startswith("Error: no existe la base")


def test_cli_reports_a_file_that_is_not_a_database_as_unreadable(tmp_path: Path) -> None:
    """Un archivo que no es SQLite es un error de apertura (2), no una traza alterada (1)."""
    path = tmp_path / "notas.txt"
    path.write_text("esto no es una base", encoding="utf-8")
    lines: list[str] = []
    assert main(["verify", "--db", str(path)], write=lines.append) == 2
    assert lines[0].startswith("Error:") and "TRAZA ALTERADA" not in lines[0]


@pytest.mark.parametrize("anchor", ["0:" + "a" * 64, "-1:" + "a" * 64])
def test_cli_rejects_an_anchor_before_the_first_entry(original: Path, anchor: str) -> None:
    with pytest.raises(SystemExit):
        main(["verify", "--db", str(original), "--ancla", anchor])


def test_cli_opens_the_database_read_only(original: Path) -> None:
    before = original.read_bytes()
    main(["verify", "--db", str(original)], write=lambda _: None)
    assert original.read_bytes() == before


def test_cli_runs_as_a_module(copy: Path) -> None:
    command = [sys.executable, "-m", "gateway.audit", "verify", "--db", str(copy)]
    intact = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
    assert intact.returncode == 0, intact.stderr
    assert "Traza íntegra" in intact.stdout

    with attacker(copy) as conn:
        conn.execute("DELETE FROM audit_log WHERE seq = 2")
    tampered = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
    assert tampered.returncode == 1
    assert "desde la entrada 2" in tampered.stdout
