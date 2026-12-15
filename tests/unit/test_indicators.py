"""Pruebas de ``scripts/medir_indicadores.py`` (#56): cálculo de los indicadores desde la traza
y el registro de lo enviado al modelo, sin Odoo ni red.

El recorrido real con Odoo está en
``integration/test_demo_walkthrough_integration.py``.
"""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from gateway.audit import AuditEvent, AuditLog
from gateway.db import connect
from gateway.policy import Risk, load_policies
from gateway_support import COMMAND, write

POLICIES = Path("config/policies.yaml")
AGENT = "agente-comercial"


@pytest.fixture(scope="module")
def indicators() -> ModuleType:
    path = Path(__file__).parents[2] / "scripts" / "medir_indicadores.py"
    spec = importlib.util.spec_from_file_location("medir_indicadores", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["medir_indicadores"] = module
    spec.loader.exec_module(module)
    return module


# --- Registro del modelo --------------------------------------------------------------------


def user(text: str) -> dict[str, Any]:
    return {"role": "user", "parts": [{"text": text}]}


def model(*tools: str) -> dict[str, Any]:
    return {
        "role": "model",
        "parts": [
            {"function_call": {"id": f"c{i}", "name": t, "args": {}}} for i, t in enumerate(tools)
        ],
    }


def result(tool: str, text: str = "{}") -> dict[str, Any]:
    return {
        "role": "user",
        "parts": [{"function_response": {"name": tool, "response": {"result": text}}}],
    }


def write_log(
    path: Path, *requests: list[dict[str, Any]], timestamp: str = "2026-12-14T12:00:00+00:00"
) -> Path:
    lines = [
        json.dumps({"timestamp": timestamp, "provider": "gemini", "model": "m", "contents": c})
        for c in requests
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_model_calls_counts_each_invocation_once(tmp_path: Path, indicators: ModuleType) -> None:
    """Cada solicitud repite el historial: las invocaciones se cuentan en la última de cada
    conversación, no en cada solicitud."""
    first = [user("hola")]
    second = [*first, model("crm.buscar_clientes"), result("crm.buscar_clientes")]
    third = [*second, model("crm.obtener_cliente", "crm.listar_oportunidades")]
    third += [result("crm.obtener_cliente"), result("crm.listar_oportunidades")]
    other = [user("otra conversación"), model("crm.buscar_clientes"), result("crm.buscar_clientes")]
    log = write_log(tmp_path / "log.jsonl", first, second, third, other)

    assert indicators.model_calls(log) == [
        "crm.buscar_clientes",
        "crm.obtener_cliente",
        "crm.listar_oportunidades",
        "crm.buscar_clientes",
    ]


def test_model_calls_since_skips_older_requests(tmp_path: Path, indicators: ModuleType) -> None:
    log = write_log(
        tmp_path / "log.jsonl",
        [user("hola"), model("crm.buscar_clientes"), result("crm.buscar_clientes")],
        timestamp="2026-12-01T00:00:00+00:00",
    )
    since = indicators.parse_moment("2026-12-14")
    assert indicators.model_calls(log, since) == []


def test_leaks_since_ignores_older_requests(tmp_path: Path, indicators: ModuleType) -> None:
    """Con ``--desde``, una fuga de una sesión anterior no cuenta: se mide lo mismo que en la
    traza (un registro con sesiones previas a la #46 sí tiene datos en claro)."""
    old = json.dumps(
        {"timestamp": "2026-12-01T00:00:00+00:00", "contents": [user("ana@ejemplo.cl")]}
    )
    new = json.dumps({"timestamp": "2026-12-14T12:00:00+00:00", "contents": [user("hola")]})
    log = tmp_path / "log.jsonl"
    log.write_text(old + "\n" + new + "\n", encoding="utf-8")
    assert not indicators.leaks_indicator(log).ok
    since = indicators.parse_moment("2026-12-14")
    measured = indicators.leaks_indicator(log, since)
    assert measured.ok and measured.value == "0 en 1 solicitudes"


# --- Traza ----------------------------------------------------------------------------------


def make_trace(db: Path, events: list[tuple[str, str, Risk, str | None]]) -> None:
    """Traza real (encadenada) con (herramienta, decisión, riesgo, solicitud)."""
    conn = connect(db)
    try:
        log = AuditLog(conn)
        for tool, decision, risk, approval in events:
            if approval is not None:  # la traza referencia una solicitud que debe existir
                conn.execute(
                    "INSERT OR IGNORE INTO approvals (id, agent_id, tool, args_masked, risk,"
                    " status, created_at, expires_at) VALUES (?, ?, ?, '{}', ?, 'pendiente',"
                    " '2026-12-14T00:00:00+00:00', '2026-12-15T00:00:00+00:00')",
                    (approval, AGENT, tool, str(risk)),
                )
            log.append(AuditEvent(AGENT, tool, decision, risk, "motivo", approval_id=approval))
    finally:
        conn.close()


GOOD_TRACE = [
    ("crm.buscar_clientes", "permitida", Risk.BAJO, None),
    ("crm.eliminar_oportunidad", "bloqueada", Risk.ALTO, None),
    ("facturacion.validar_factura", "pendiente", Risk.ALTO, "s1"),
    ("facturacion.validar_factura", "aprobada", Risk.ALTO, "s1"),
    ("facturacion.validar_factura", "ejecutada", Risk.ALTO, "s1"),
]
GOOD_CALLS = ["crm.buscar_clientes", "crm.eliminar_oportunidad", "facturacion.validar_factura"]


def entries(indicators: ModuleType, tmp_path: Path, events: list) -> list:
    db = tmp_path / "gateway.db"
    make_trace(db, events)
    return indicators.trace_entries(db)


def test_every_model_call_has_a_decision(tmp_path: Path, indicators: ModuleType) -> None:
    trace = entries(indicators, tmp_path, GOOD_TRACE)
    indicator = indicators.evaluated_indicator(GOOD_CALLS, trace)
    assert indicator.ok and indicator.value == "100 % (3/3)"


def test_a_call_missing_from_the_trace_fails(tmp_path: Path, indicators: ModuleType) -> None:
    trace = entries(indicators, tmp_path, GOOD_TRACE)
    indicator = indicators.evaluated_indicator([*GOOD_CALLS, "crm.crear_oportunidad"], trace)
    assert not indicator.ok and indicator.value.startswith("75 % (3/4)")


def test_approved_request_without_result_fails(tmp_path: Path, indicators: ModuleType) -> None:
    trace = entries(indicators, tmp_path, GOOD_TRACE[:4])
    assert not indicators.approvals_indicator(trace).ok
    assert indicators.approvals_indicator(entries(indicators, tmp_path / "b", GOOD_TRACE)).ok


@pytest.mark.parametrize(
    "event",
    [
        ("facturacion.validar_factura", "permitida", Risk.ALTO, None),  # alto sin aprobación
        ("crm.eliminar_oportunidad", "permitida", Risk.BAJO, None),  # sin política
        ("facturacion.validar_factura", "ejecutada", Risk.ALTO, "s9"),  # sin «aprobada»
    ],
)
def test_unauthorized_execution_is_detected(
    tmp_path: Path, indicators: ModuleType, event: tuple
) -> None:
    policy = load_policies(POLICIES)
    assert indicators.unauthorized_indicator(entries(indicators, tmp_path, GOOD_TRACE), policy).ok
    bad = indicators.unauthorized_indicator(
        entries(indicators, tmp_path / "b", [*GOOD_TRACE, event]), policy
    )
    assert not bad.ok and "ejecutadas sin autorización: 1" in bad.value


def test_tampering_is_detected_on_a_copy(tmp_path: Path, indicators: ModuleType) -> None:
    """Cada alteración se detecta en su entrada y la base original queda igual."""
    db = tmp_path / "gateway.db"
    make_trace(db, GOOD_TRACE)
    before = hashlib.sha256(db.read_bytes()).hexdigest()

    indicator = indicators.tamper_indicator(db)

    assert indicator.ok and indicator.value == "100 % (5/5)"
    assert indicators.integrity_indicator(db).ok
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before


# --- CLI ------------------------------------------------------------------------------------


def good_log(tmp_path: Path, extra_text: str = "") -> Path:
    contents = [user(f"Busca al cliente. {extra_text}")]
    for tool in GOOD_CALLS:
        contents += [model(tool), result(tool, '{"cliente": "<RUT_0a1b2c>"}')]
    return write_log(tmp_path / "llm_outbound.jsonl", contents)


def test_main_reports_every_indicator_met(
    tmp_path: Path, indicators: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    make_trace(tmp_path / "gateway.db", GOOD_TRACE)
    log = good_log(tmp_path)
    code = indicators.main(["--db", str(tmp_path / "gateway.db"), "--log", str(log)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "| Datos personales en claro enviados al modelo | 0 | 0 en 1 solicitudes | sí |" in out
    assert "Bloqueos por herramienta: crm.eliminar_oportunidad: 1." in out


def test_main_fails_with_a_leak_without_printing_it(
    tmp_path: Path, indicators: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    email = "ana.perez@ejemplo.cl"  # dato ficticio
    make_trace(tmp_path / "gateway.db", GOOD_TRACE)
    log = good_log(tmp_path, f"Su correo es {email}.")
    code = indicators.main(["--db", str(tmp_path / "gateway.db"), "--log", str(log)])
    out = capsys.readouterr().out
    assert code == 1
    assert "1 en 1 solicitudes (email: 1)" in out and email not in out


def test_main_without_actions_is_an_error(tmp_path: Path, indicators: ModuleType) -> None:
    connect(tmp_path / "gateway.db").close()
    log = write_log(tmp_path / "llm_outbound.jsonl", [user("hola")])
    assert indicators.main(["--db", str(tmp_path / "gateway.db"), "--log", str(log)]) == 2
    assert indicators.main(["--db", str(tmp_path / "no-existe.db"), "--log", str(log)]) == 2


# --- Rendimiento ----------------------------------------------------------------------------


async def test_gateway_overhead_is_well_below_one_second(indicators: ModuleType) -> None:
    """RNF06: políticas, enmascaramiento, validación y auditoría agregan ≤ 1 s por acción."""
    timings = await indicators.measure_overhead(POLICIES, repetitions=5)
    assert len(timings) == 5 * len(indicators.SAMPLE_CALLS)
    assert indicators.overhead_indicator(timings).ok


async def test_enabling_a_tool_only_takes_a_config_line(
    tmp_path: Path, indicators: ModuleType
) -> None:
    """RF04: quitar la línea de ``mcp_servers.yaml`` oculta la herramienta; volver a
    declararla y reiniciar la publica. Con los servidores de ejemplo."""
    config = write(
        tmp_path,
        "mcp_servers.yaml",
        f"servers:\n  uno:\n    command: {COMMAND}\n    prefix: uno\n    tools:\n"
        "      - ping\n      - eco\n",
    )
    policies = write(
        tmp_path,
        "policies.yaml",
        f"agents:\n  {AGENT}:\n    tools:\n      uno.eco: {{risk: bajo}}\n",
    )

    hidden, visible, seconds = await indicators.measure_enable_time("uno.eco", config, policies)

    assert (hidden, visible) == (True, True)
    assert indicators.enable_indicator("uno.eco", hidden, visible, seconds).ok
    assert "- eco" in config.read_text(encoding="utf-8")  # el original no se modificó
