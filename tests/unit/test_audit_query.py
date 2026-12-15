"""Pruebas de la consulta de la traza por API y CLI (#48, historia #18; RS-AUD-02).

Criterio de la tarea: se puede filtrar por fecha, agente, herramienta y decisión. Además, los
escenarios de la historia: cada entrada muestra fecha, agente, herramienta, registros de Odoo,
decisión y aprobador; una traza vacía lo indica; y la respuesta no trae datos sensibles en claro.

``AuditLog.query`` y el CLI usan una base temporal; la API se prueba con el gateway real
levantado con servidores de ejemplo (sin Odoo).
"""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from common.rut import format_rut
from gateway import audit as audit_module
from gateway.audit import (
    MAX_LIMIT,
    AuditEvent,
    AuditFilter,
    AuditLog,
    entry_view,
    parse_moment,
)
from gateway.audit_cli import main
from gateway.db import connect
from gateway.masking.detectors import SensitiveDataDetector, load_masking_config
from gateway.policy import Risk
from gateway.settings import GatewaySettings
from gateway_support import TWO_SERVERS, mcp_client, running_gateway

AGENT = "agente-comercial"
OTHER = "agente-consulta"

# Datos personales ficticios: no deben salir en claro de la consulta.
RUT = format_rut(12_345_678)
EMAIL = "ana.perez@ejemplo.cl"

POLICIES = """
default: deny
agents:
  agente-comercial:
    tools:
      uno.eco:
        risk: bajo
"""


def at(day: int, hour: int = 12) -> datetime:
    return datetime(2026, 12, day, hour, tzinfo=UTC)


class Clock(datetime):
    """Reloj fijo para ``gateway.audit``: así cada entrada tiene la fecha que indica la prueba."""

    moment = at(1)

    @classmethod
    def now(cls, tz: Any = None) -> datetime:  # noqa: ARG003
        return cls.moment


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> type[Clock]:
    monkeypatch.setattr(audit_module, "datetime", Clock)
    return Clock


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "gateway.db"


@pytest.fixture
def audit(db_path: Path) -> AuditLog:
    detector = SensitiveDataDetector(load_masking_config())
    return AuditLog(connect(db_path), detector)


def add(audit: AuditLog, clock: type[Clock], moment: datetime, **changes: Any) -> None:
    fields: dict[str, Any] = {
        "agent_id": AGENT,
        "tool": "crm.buscar_clientes",
        "decision": "permitida",
        "risk": Risk.BAJO,
        "reason": "política: riesgo bajo",
        "odoo_refs": ["res.partner:7"],
    }
    clock.moment = moment
    audit.append(AuditEvent(**(fields | changes)))


@pytest.fixture
def sample(audit: AuditLog, clock: type[Clock]) -> AuditLog:
    """Seis entradas entre el 1 y el 4 de diciembre, de dos agentes y varias decisiones."""
    add(audit, clock, at(1, 9))  # 1
    add(audit, clock, at(1, 18), tool="crm.eliminar_oportunidad", decision="bloqueada")  # 2
    add(audit, clock, at(2), agent_id=OTHER)  # 3
    add(  # 4
        audit,
        clock,
        at(3),
        tool="facturacion.validar_factura",
        decision="pendiente",
        risk=Risk.ALTO,
    )
    add(  # 5
        audit,
        clock,
        at(3, 15),
        tool="facturacion.validar_factura",
        decision="aprobada",
        risk=Risk.ALTO,
        approver="supervisor-ana",
        odoo_refs=["account.move:20"],
    )
    add(audit, clock, at(4), agent_id=OTHER, decision="bloqueada")  # 6
    return audit


def seqs(audit: AuditLog, **filters: Any) -> list[int]:
    return [entry.seq for entry in audit.query(AuditFilter.from_text(**filters)).entries]


# --- AuditLog.query ----------------------------------------------------------------------


def test_without_filters_returns_everything_newest_first(sample: AuditLog) -> None:
    page = sample.query()

    assert [entry.seq for entry in page.entries] == [6, 5, 4, 3, 2, 1]
    assert page.total == 6


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"decision": "bloqueada"}, [6, 2]),
        ({"agente": OTHER}, [6, 3]),
        ({"herramienta": "facturacion.validar_factura"}, [5, 4]),
        ({"desde": "2026-12-03"}, [6, 5, 4]),
        ({"hasta": "2026-12-01"}, [2, 1]),  # una fecha «hasta» incluye todo ese día
        ({"desde": "2026-12-02", "hasta": "2026-12-03"}, [5, 4, 3]),
        ({"desde": "2026-12-01T12:00:00", "hasta": "2026-12-03T12:00:00"}, [4, 3, 2]),
        ({"desde": "2026-12-01T10:00:00-03:00"}, [6, 5, 4, 3, 2]),  # 13:00 UTC
        ({"agente": AGENT, "decision": "bloqueada"}, [2]),
        ({"agente": OTHER, "herramienta": "crm.buscar_clientes", "desde": "2026-12-03"}, [6]),
        ({"agente": "agente-inexistente"}, []),
    ],
)
def test_filters_by_date_agent_tool_and_decision(
    sample: AuditLog, filters: dict[str, str], expected: list[int]
) -> None:
    assert seqs(sample, **filters) == expected


def test_pagination_reports_the_total_of_the_filter(sample: AuditLog) -> None:
    first = sample.query(limit=4)
    second = sample.query(limit=4, offset=4)
    blocked = sample.query(AuditFilter(decision="bloqueada"), limit=1)

    assert [e.seq for e in first.entries] == [6, 5, 4, 3]
    assert [e.seq for e in second.entries] == [2, 1]
    assert first.total == second.total == 6
    assert [e.seq for e in blocked.entries] == [6]
    assert blocked.total == 2


def test_empty_trail_has_no_entries(audit: AuditLog) -> None:
    page = audit.query()

    assert page.entries == []
    assert page.total == 0


@pytest.mark.parametrize(
    "filters",
    [{"decision": "borrada"}, {"desde": "ayer"}, {"hasta": "2026-13-01"}],
)
def test_invalid_filters_are_rejected(filters: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        AuditFilter.from_text(**filters)


@pytest.mark.parametrize(("limit", "offset"), [(0, 0), (MAX_LIMIT + 1, 0), (10, -1)])
def test_invalid_page_is_rejected(audit: AuditLog, limit: int, offset: int) -> None:
    with pytest.raises(ValueError):
        audit.query(limit=limit, offset=offset)


def test_query_does_not_modify_the_trail(sample: AuditLog) -> None:
    before = [tuple(row) for row in sample.conn.execute("SELECT * FROM audit_log")]
    sample.query(AuditFilter(decision="bloqueada"), limit=1)

    assert [tuple(row) for row in sample.conn.execute("SELECT * FROM audit_log")] == before


def test_until_date_is_exclusive_on_the_next_day() -> None:
    assert parse_moment("2026-12-01", end=True) == at(2, 0)
    assert parse_moment("2026-12-01") == at(1, 0)


def test_entry_view_shows_what_the_auditor_needs(sample: AuditLog) -> None:
    view = entry_view(sample.query(AuditFilter(decision="aprobada")).entries[0])

    assert view["fecha"] == at(3, 15).isoformat()
    assert view["agente"] == AGENT
    assert view["herramienta"] == "facturacion.validar_factura"
    assert view["registros_odoo"] == ["account.move:20"]
    assert view["decision"] == "aprobada"
    assert view["aprobador"] == "supervisor-ana"
    assert view["riesgo"] == "alto"


# --- CLI ---------------------------------------------------------------------------------


def run_cli(db_path: Path, *argv: str) -> tuple[int, str]:
    output: list[str] = []
    code = main(["list", *argv], settings=GatewaySettings(db_path=db_path), write=output.append)
    return code, "\n".join(output)


def table_seqs(output: str) -> list[int]:
    lines = output.splitlines()[1:]
    return [int(line.split()[0]) for line in lines if line and line.split()[0].isdigit()]


def test_cli_lists_the_trail_with_every_column(sample: AuditLog, db_path: Path) -> None:
    code, output = run_cli(db_path)

    assert code == 0
    header = output.splitlines()[0].split()
    for column in ("FECHA", "AGENTE", "HERRAMIENTA", "DECISIÓN", "APROBADOR", "REGISTROS"):
        assert column in header
    assert table_seqs(output) == [6, 5, 4, 3, 2, 1]
    approved = next(line for line in output.splitlines() if line.startswith("5 "))
    assert "2026-12-03 15:00:00" in approved
    assert "supervisor-ana" in approved
    assert "account.move:20" in approved
    assert "Entradas 1–6 de 6" in output


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--decision", "bloqueada"], [6, 2]),
        (["--agente", OTHER], [6, 3]),
        (["--herramienta", "facturacion.validar_factura"], [5, 4]),
        (["--desde", "2026-12-02", "--hasta", "2026-12-03"], [5, 4, 3]),
    ],
)
def test_cli_filters(sample: AuditLog, db_path: Path, argv: list[str], expected: list[int]) -> None:
    code, output = run_cli(db_path, *argv)

    assert code == 0
    assert table_seqs(output) == expected


def test_cli_paginates(sample: AuditLog, db_path: Path) -> None:
    code, output = run_cli(db_path, "--limite", "2", "--offset", "2")

    assert code == 0
    assert table_seqs(output) == [4, 3]
    assert "Entradas 3–4 de 6" in output
    assert "--offset 4" in output


def test_cli_json_matches_the_api_shape(sample: AuditLog, db_path: Path) -> None:
    code, output = run_cli(db_path, "--decision", "aprobada", "--json")

    data = json.loads(output)
    assert code == 0
    assert data["total"] == 1
    assert data["entradas"][0]["aprobador"] == "supervisor-ana"


def test_cli_on_an_empty_trail(audit: AuditLog, db_path: Path) -> None:
    assert run_cli(db_path) == (0, "No hay entradas en la traza.")
    assert run_cli(db_path, "--decision", "bloqueada") == (
        0,
        "No hay entradas que cumplan el filtro.",
    )


def test_cli_reports_an_invalid_date(audit: AuditLog, db_path: Path) -> None:
    code, output = run_cli(db_path, "--desde", "ayer")

    assert code == 1
    assert output.startswith("error: fecha inválida")


def test_cli_rejects_an_unknown_decision(db_path: Path) -> None:
    with pytest.raises(SystemExit):
        run_cli(db_path, "--decision", "borrada")


# --- API ---------------------------------------------------------------------------------


async def test_api_lists_filters_and_paginates(sample: AuditLog, tmp_path: Path) -> None:
    with running_gateway(tmp_path, TWO_SERVERS, POLICIES) as url:
        async with httpx.AsyncClient(base_url=url) as http:
            everything = (await http.get("/api/audit")).json()
            blocked = (await http.get("/api/audit", params={"decision": "bloqueada"})).json()
            filtered = await http.get(
                "/api/audit",
                params={
                    "agente": AGENT,
                    "herramienta": "facturacion.validar_factura",
                    "desde": "2026-12-03",
                    "hasta": "2026-12-03",
                    "limite": 1,
                    "offset": 1,
                },
            )

    assert [e["seq"] for e in everything["entradas"]] == [6, 5, 4, 3, 2, 1]
    assert everything["total"] == 6
    assert [e["seq"] for e in blocked["entradas"]] == [6, 2]
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 2
    assert [e["seq"] for e in filtered.json()["entradas"]] == [4]


@pytest.mark.parametrize(
    ("params", "status"),
    [
        ({"decision": "borrada"}, 400),
        ({"desde": "ayer"}, 400),
        ({"limite": MAX_LIMIT + 1}, 422),
        ({"offset": -1}, 422),
    ],
)
async def test_api_rejects_invalid_parameters(
    tmp_path: Path, params: dict[str, Any], status: int
) -> None:
    with running_gateway(tmp_path, TWO_SERVERS, POLICIES) as url:
        async with httpx.AsyncClient(base_url=url) as http:
            response = await http.get("/api/audit", params=params)

    assert response.status_code == status


async def test_api_on_an_empty_trail(tmp_path: Path) -> None:
    with running_gateway(tmp_path, TWO_SERVERS, POLICIES) as url:
        async with httpx.AsyncClient(base_url=url) as http:
            response = await http.get("/api/audit")

    assert response.json() == {"total": 0, "limite": 100, "offset": 0, "entradas": []}


async def test_api_shows_the_decisions_of_the_running_gateway(tmp_path: Path) -> None:
    """Una invocación bloqueada por la política aparece al filtrar por ``bloqueada``."""
    with running_gateway(tmp_path, TWO_SERVERS, POLICIES) as url:
        async with mcp_client(url, AGENT) as client:
            await client.call_tool("uno.eco", {"texto": "hola"})
            await client.call_tool("uno.ping", {})
        async with httpx.AsyncClient(base_url=url) as http:
            response = await http.get("/api/audit", params={"decision": "bloqueada"})

    entries = response.json()["entradas"]
    assert [(e["agente"], e["herramienta"], e["decision"]) for e in entries] == [
        (AGENT, "uno.ping", "bloqueada")
    ]


async def test_api_never_returns_sensitive_data_in_clear(
    audit: AuditLog, clock: type[Clock], tmp_path: Path
) -> None:
    """RS-AUD-02: la consulta devuelve los argumentos tal como se guardaron, redactados."""
    add(audit, clock, at(5), args_masked={"rut": RUT, "nota": f"escribir a {EMAIL}"})
    with running_gateway(tmp_path, TWO_SERVERS, POLICIES) as url:
        async with httpx.AsyncClient(base_url=url) as http:
            body = (await http.get("/api/audit")).text
    _, cli_output = await asyncio.to_thread(run_cli, tmp_path / "gateway.db", "--json")

    for output in (body, cli_output):
        assert RUT not in output
        assert EMAIL not in output
        assert "[rut]" in output
        assert "[email]" in output


# --- Revisión del PR: apertura en solo lectura, fechas compactas y CLI unificado ---------


def test_list_does_not_create_a_missing_database(tmp_path: Path) -> None:
    """Con una ruta equivocada, ``list`` da un error y no crea una base vacía."""
    path = tmp_path / "otra" / "gateway.db"
    output: list[str] = []
    assert main(["list", "--db", str(path)], write=output.append) == 2
    assert not path.exists() and not path.parent.exists()
    assert output[0].startswith("Error: no existe la base")


def test_list_reports_a_file_that_is_not_a_database(tmp_path: Path) -> None:
    path = tmp_path / "notas.txt"
    path.write_text("esto no es una base", encoding="utf-8")
    output: list[str] = []
    assert main(["list", "--db", str(path)], write=output.append) == 2
    assert output[0].startswith("Error:")


def test_compact_date_in_hasta_covers_the_whole_day() -> None:
    assert parse_moment("20261204", end=True) == parse_moment("2026-12-04", end=True)


def test_list_and_verify_share_one_cli(tmp_path: Path) -> None:
    """``python -m gateway.audit`` ofrece los dos comandos: consulta (#48) e integridad (#49)."""
    from gateway.audit import main as module_main

    log = AuditLog(connect(tmp_path / "gateway.db"))
    log.append(AuditEvent("agente-comercial", "crm.buscar_clientes", "permitida", Risk.BAJO, "ok"))
    db = str(tmp_path / "gateway.db")
    output: list[str] = []
    assert module_main(["list", "--db", db], write=output.append) == 0
    assert module_main(["verify", "--db", db], write=output.append) == 0
    assert any("crm.buscar_clientes" in line for line in output)
    assert any(line.startswith("Traza íntegra: 1 entradas") for line in output)
