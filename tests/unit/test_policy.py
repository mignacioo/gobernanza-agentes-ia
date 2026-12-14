"""Pruebas del motor de políticas (#31)."""

import logging
import time
from pathlib import Path

import pytest

from common.config import ConfigError, load_mcp_servers_config
from gateway.policy import Decision, PolicyEngine, Risk, load_policies

AGENT = "agente-comercial"

# Política local de prueba: sin plantillas, para que cada caso sea explícito.
POLICY = """
default: deny
agents:
  agente-comercial:
    tools:
      crm.buscar_clientes: {risk: bajo}
      crm.crear_oportunidad: {risk: medio}
      facturacion.validar_factura:
        risk: alto
        require_justification: true
      facturacion.crear_borrador_desde_oportunidad:
        risk: medio
        escalate_if: {field: monto_total, gt: 5000000, to: alto}
      crm.actualizar_oportunidad:
        risk: bajo
        escalate_if:
          - {field: etapa, eq: ganada, to: alto}
          - {field: probabilidad, gte: 50, to: medio}
"""


def write(directory: Path, name: str, content: str) -> Path:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


@pytest.fixture
def engine(tmp_path: Path) -> PolicyEngine:
    return load_policies(write(tmp_path, "policies.yaml", POLICY))


BORRADOR = "facturacion.crear_borrador_desde_oportunidad"


@pytest.mark.parametrize(
    ("agent", "tool", "args", "justification", "expected"),
    [
        # Denegación por defecto.
        ("agente-desconocido", "crm.buscar_clientes", {}, None, (False, Risk.ALTO)),
        (AGENT, "crm.eliminar_cliente", {}, None, (False, Risk.ALTO)),
        (AGENT, "facturacion.consultar_facturas", {}, None, (False, Risk.ALTO)),
        ("", "crm.buscar_clientes", {}, None, (False, Risk.ALTO)),
        # Riesgo declarado.
        (AGENT, "crm.buscar_clientes", {"texto": "Rojas"}, None, (True, Risk.BAJO)),
        (AGENT, "crm.crear_oportunidad", {}, None, (True, Risk.MEDIO)),
        # escalate_if con gt: solo sobre el umbral.
        (AGENT, BORRADOR, {"monto_total": 5_000_000}, None, (True, Risk.MEDIO)),
        (AGENT, BORRADOR, {"monto_total": 5_000_001}, None, (True, Risk.ALTO)),
        (AGENT, BORRADOR, {}, None, (True, Risk.MEDIO)),
        # Un valor que no se puede comparar sube el riesgo (ante la duda, más riesgo).
        (AGENT, BORRADOR, {"monto_total": "6000000"}, None, (True, Risk.ALTO)),
        (AGENT, BORRADOR, {"monto_total": True}, None, (True, Risk.ALTO)),
        # Varias reglas: gana la más alta y nunca se baja el riesgo.
        (AGENT, "crm.actualizar_oportunidad", {"probabilidad": 60}, None, (True, Risk.MEDIO)),
        (AGENT, "crm.actualizar_oportunidad", {"etapa": "ganada"}, None, (True, Risk.ALTO)),
        (
            AGENT,
            "crm.actualizar_oportunidad",
            {"etapa": "ganada", "probabilidad": 90},
            None,
            (True, Risk.ALTO),
        ),
        (AGENT, "crm.actualizar_oportunidad", {"etapa": "nueva"}, None, (True, Risk.BAJO)),
        # require_justification.
        (AGENT, "facturacion.validar_factura", {"factura_id": 1}, None, (False, Risk.ALTO)),
        (AGENT, "facturacion.validar_factura", {"factura_id": 1}, "   ", (False, Risk.ALTO)),
        (
            AGENT,
            "facturacion.validar_factura",
            {"factura_id": 1},
            "El cliente confirmó la compra",
            (True, Risk.ALTO),
        ),
    ],
)
def test_evaluate(
    engine: PolicyEngine,
    agent: str,
    tool: str,
    args: dict,
    justification: str | None,
    expected: tuple[bool, Risk],
) -> None:
    decision = engine.evaluate(agent, tool, args, justification=justification)
    assert isinstance(decision, Decision)
    assert (decision.allowed, decision.risk) == expected
    assert decision.reason


def test_reasons_explain_the_decision(engine: PolicyEngine) -> None:
    """El motivo sirve para la auditoría y para el mensaje al agente."""
    up = engine.evaluate(AGENT, BORRADOR, {"monto_total": 9_000_000})
    assert up.reason == "riesgo medio por política; sube a alto por monto_total"
    denied = engine.evaluate(AGENT, "crm.eliminar_cliente", {})
    assert denied.reason == "crm.eliminar_cliente no está permitida para agente-comercial"
    assert "no tiene política" in engine.evaluate("otro", "crm.buscar_clientes").reason


def test_allowed_tools(engine: PolicyEngine) -> None:
    assert engine.allowed_tools(AGENT) == {
        "crm.buscar_clientes",
        "crm.crear_oportunidad",
        "crm.actualizar_oportunidad",
        "facturacion.validar_factura",
        BORRADOR,
    }
    assert engine.allowed_tools("agente-desconocido") == set()


# --- Plantillas y ajuste local ----------------------------------------------------------

TEMPLATE_A = """
agents:
  agente-comercial:
    tools:
      crm.buscar_clientes: {risk: bajo}
      crm.crear_oportunidad: {risk: bajo}
      crm.actualizar_oportunidad: {risk: medio}
"""
TEMPLATE_B = """
agents:
  agente-comercial:
    tools:
      crm.crear_oportunidad: {risk: medio}
  agente-consulta:
    tools:
      crm.buscar_clientes: {risk: bajo}
"""


def test_extends_merges_templates_in_order_and_local_adjusts(tmp_path: Path) -> None:
    write(tmp_path, "policies/base/a.yaml", TEMPLATE_A)
    write(tmp_path, "policies/base/b.yaml", TEMPLATE_B)
    local = """
extends: [base/a.yaml, base/b.yaml]
agents:
  agente-comercial:
    tools:
      crm.buscar_clientes: {risk: medio}   # ajusta el riesgo de la plantilla
      crm.actualizar_oportunidad: null     # quita una herramienta heredada
"""
    engine = load_policies(write(tmp_path, "policies.yaml", local))

    assert engine.allowed_tools(AGENT) == {"crm.buscar_clientes", "crm.crear_oportunidad"}
    assert engine.allowed_tools("agente-consulta") == {"crm.buscar_clientes"}
    # b.yaml (posterior) reemplaza a a.yaml; el archivo local reemplaza a ambas.
    assert engine.evaluate(AGENT, "crm.crear_oportunidad").risk is Risk.MEDIO
    assert engine.evaluate(AGENT, "crm.buscar_clientes").risk is Risk.MEDIO
    assert not engine.evaluate(AGENT, "crm.actualizar_oportunidad").allowed


@pytest.mark.parametrize(
    ("extends", "expected"),
    [
        ("[../../secreto.yaml]", "está fuera de"),
        ("[base/no_existe.yaml]", "no existe el archivo"),
    ],
)
def test_extends_only_reads_existing_templates_inside_policies_dir(
    tmp_path: Path, extends: str, expected: str
) -> None:
    write(tmp_path, "secreto.yaml", TEMPLATE_A)
    path = write(tmp_path, "policies.yaml", f"extends: {extends}\n")
    with pytest.raises(ConfigError, match=expected):
        load_policies(path)


def test_template_cannot_extend(tmp_path: Path) -> None:
    write(tmp_path, "policies/base/a.yaml", "extends: [base/b.yaml]\n")
    with pytest.raises(ConfigError, match="una plantilla no puede usar extends"):
        load_policies(write(tmp_path, "policies.yaml", "extends: [base/a.yaml]\n"))


# --- Validación del archivo -------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("default: allow\n", "default: valor no permitido"),
        (POLICY.replace("risk: bajo}", "risk: critico}", 1), "risk: valor no permitido"),
        (
            POLICY.replace("{risk: medio}", "{risk: medio, aprobar: true}"),
            "aprobar: campo desconocido",
        ),
        (POLICY.replace("crm.buscar_clientes:", "buscar_clientes:"), "formato inválido"),
        (POLICY.replace("gt: 5000000", "gt: 1, lt: 9"), "exactamente una comparación"),
        (POLICY.replace("gt: 5000000", "gt: mucho"), "debe ser un número"),
        (POLICY.replace("agente-comercial:", "Agente Comercial:"), "formato inválido"),
    ],
)
def test_invalid_policy_gives_readable_error(tmp_path: Path, content: str, expected: str) -> None:
    with pytest.raises(ConfigError, match="configuración inválida") as caught:
        load_policies(write(tmp_path, "policies.yaml", content))
    assert expected in str(caught.value)


def test_empty_file_denies_everything(tmp_path: Path) -> None:
    engine = load_policies(write(tmp_path, "policies.yaml", ""))
    assert not engine.evaluate(AGENT, "crm.buscar_clientes").allowed


def test_unknown_tools_produce_a_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Herramientas de la política que no existen en mcp_servers.yaml → advertencia."""
    with caplog.at_level(logging.WARNING, logger="gateway.policy"):
        load_policies(
            write(tmp_path, "policies.yaml", POLICY),
            known_tools={"crm.buscar_clientes", "crm.crear_oportunidad"},
        )
    warned = sorted(record.getMessage() for record in caplog.records)
    assert len(warned) == 3
    assert "facturacion.validar_factura no existe en mcp_servers.yaml" in " ".join(warned)


# --- Archivos versionados ---------------------------------------------------------------


def known_tools() -> set[str]:
    servers = load_mcp_servers_config().servers.values()
    return {tool for server in servers for tool in server.qualified_tools()}


def test_repository_policies_are_valid_and_match_mcp_servers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """config/policies.yaml carga, usa sus plantillas y no menciona herramientas inexistentes."""
    with caplog.at_level(logging.WARNING, logger="gateway.policy"):
        engine = load_policies("config/policies.yaml", known_tools())
    assert caplog.records == []
    assert engine.evaluate(AGENT, "facturacion.validar_factura", {}, justification="x").risk == (
        Risk.ALTO
    )
    assert engine.evaluate(AGENT, "crm.actualizar_oportunidad", {"etapa": "ganada"}).risk == (
        Risk.ALTO
    )


@pytest.mark.parametrize(
    "template", sorted(p.name for p in Path("config/policies/base").glob("*.yaml"))
)
def test_base_templates_are_valid(tmp_path: Path, template: str) -> None:
    """Cada plantilla base se puede seleccionar sola y solo usa herramientas existentes."""
    base = Path("config/policies/base").resolve()
    write(tmp_path, f"policies/base/{template}", (base / template).read_text(encoding="utf-8"))
    engine = load_policies(write(tmp_path, "policies.yaml", f"extends: [base/{template}]\n"))
    tools = set().union(*(engine.allowed_tools(a) for a in ("agente-comercial", "agente-consulta")))
    assert tools
    assert tools <= known_tools()


@pytest.mark.parametrize(("amount", "risk"), [(5_000_000, Risk.MEDIO), (5_000_001, Risk.ALTO)])
def test_repository_invoice_draft_escalates_on_declared_amount(amount: int, risk: Risk) -> None:
    """La plantilla de facturación sube a riesgo alto por monto_esperado, el argumento que
    recibe crear_borrador_desde_oportunidad (el servidor lo verifica contra Odoo)."""
    engine = load_policies("config/policies.yaml", known_tools())
    decision = engine.evaluate(
        "agente-comercial",
        "facturacion.crear_borrador_desde_oportunidad",
        {"oportunidad_id": 46, "monto_esperado": amount},
    )
    assert (decision.allowed, decision.risk) == (True, risk)


def test_evaluation_takes_less_than_one_second(engine: PolicyEngine) -> None:
    """Criterio de #31: la evaluación toma < 1 s. Se mide con 10.000 evaluaciones."""
    start = time.perf_counter()
    for _ in range(10_000):
        engine.evaluate(AGENT, BORRADOR, {"monto_total": 6_000_000})
    elapsed = time.perf_counter() - start
    assert elapsed < 1.0, f"10.000 evaluaciones tardaron {elapsed:.3f} s"


# --- Condiciones de bloqueo (#42) -------------------------------------------------------

DENY_POLICY = """
agents:
  agente-comercial:
    tools:
      crm.crear_oportunidad:
        risk: medio
        deny_if:
          - {field: monto_esperado, gt: 1000000000}
          - {field: nombre, eq: "borrar todo"}
"""


@pytest.mark.parametrize(
    ("arguments", "allowed"),
    [
        ({"monto_esperado": 5_000_000, "nombre": "Licencias"}, True),
        ({"monto_esperado": 1_000_000_000}, True),  # en el límite: gt no lo incluye
        ({"monto_esperado": 1_000_000_001}, False),
        ({"monto_esperado": "mucho"}, False),  # tipo no comparable: ante la duda, se bloquea
        ({"nombre": "borrar todo"}, False),
        ({}, True),  # el campo no viene: la condición no aplica
    ],
)
def test_deny_if_blocks_matching_arguments(tmp_path: Path, arguments: dict, allowed: bool) -> None:
    engine = load_policies(write(tmp_path, "policies.yaml", DENY_POLICY))
    decision = engine.evaluate(AGENT, "crm.crear_oportunidad", arguments)
    assert decision.allowed is allowed
    if not allowed:
        assert "bloqueado por deny_if" in decision.reason
        assert not decision.missing_justification


def test_deny_if_does_not_take_a_target_risk(tmp_path: Path) -> None:
    content = DENY_POLICY.replace("gt: 1000000000}", "gt: 1000000000, to: alto}")
    with pytest.raises(ConfigError, match="to: campo desconocido"):
        load_policies(write(tmp_path, "policies.yaml", content))
