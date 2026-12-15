"""Pruebas de seguridad del enmascaramiento en el gateway y el agente (#46, historia #17).

RS-DAT-01: el modelo solo recibe tokens (``<RUT_7f3a9c>``) y Odoo recibe los valores reales,
que el gateway recupera de la bóveda en el equipo local. RS-DAT-02 y RS-AUD-02: lo enviado al
modelo (``logs/llm_outbound.jsonl``), las aprobaciones y la traza no tienen datos en claro.

Tres partes:

- ``Gateway`` con un servidor downstream falso que devuelve una ficha de cliente y registra los
  argumentos que recibe (escenarios de #17).
- Punta a punta sin Odoo: agente con Gemini simulado → gateway real → servidor de ejemplo, y
  ``scripts/verificar_fugas.py`` sobre el registro resultante (criterio 1 de #46).
- Integración con Odoo (marca ``integration``): la ficha llega enmascarada y una búsqueda por
  el token del RUT encuentra al cliente (criterio 2 de #46).
"""

import importlib.util
import json
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import mcp_types as types
import pytest
from fastapi.testclient import TestClient
from google.genai import types as gtypes

from agent.core import Agent
from agent.gateway_client import GatewayClient, GatewayUnavailable
from agent.providers import OutboundLog
from agent.providers.fake import FakeProvider
from agent.providers.gemini import GeminiProvider, GeminiSettings
from common.rut import format_rut
from gateway.app import INVALID_PROTECTED_DATA, JUSTIFICATION, Gateway, create_app
from gateway.approvals import ApprovalQueue
from gateway.audit import AuditLog
from gateway.db import connect
from gateway.downstream import ToolRoute
from gateway.masking.detectors import SensitiveDataDetector, load_masking_config
from gateway.masking.vault import TOKEN_PATTERN, TokenVault, VaultError, load_vault_key
from gateway.policy import load_policies
from gateway.settings import GatewaySettings
from gateway_support import TWO_SERVERS, mcp_client, running_gateway, text, write

AGENT = "agente-comercial"

# Datos personales ficticios.
RUT = format_rut(12_345_678)
EMAIL = "ana.perez@ejemplo.cl"
PHONE = "+56 9 1234 5678"
ADDRESS = "Av. Siempre Viva 742, Providencia"
CLEAR_VALUES = (RUT, EMAIL, PHONE, ADDRESS)

CUSTOMER = {
    "cliente": {
        "id": 7,
        "nombre": "Comercial Ejemplo SpA",
        "rut": RUT,
        "correo": EMAIL,
        "telefono": PHONE,
        "direccion": ADDRESS,
        "notas": f"Pidió que lo llamen al {PHONE}.",
        "ciudad": "Santiago",
    },
    "odoo_refs": ["res.partner:7"],
}

POLICIES = """
agents:
  agente-comercial:
    tools:
      crm.obtener_cliente: {risk: bajo}
      crm.buscar_clientes: {risk: bajo}
      crm.actualizar_cliente: {risk: alto, require_justification: true}
"""
SCHEMA = {
    "type": "object",
    "properties": {"texto": {"type": "string", "maxLength": 30}, "cliente_id": {"type": "integer"}},
}


def token_for(gateway: Gateway, value: str, kind: str) -> str:
    assert gateway.vault is not None
    return gateway.vault.tokenize(value, kind)


def assert_no_clear_values(text: str) -> None:
    leaked = [value for value in CLEAR_VALUES if value in text]
    assert not leaked, "hay datos sensibles en claro"


class FakeDownstream:
    """Servidor CRM falso: ``obtener_cliente`` devuelve la ficha, ``buscar_clientes`` un
    texto sin datos sensibles; registra los argumentos recibidos."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.routes = {
            f"crm.{name}": ToolRoute(
                f"crm.{name}", "crm", name, types.Tool(name=name, input_schema=SCHEMA)
            )
            for name in ("obtener_cliente", "buscar_clientes", "actualizar_cliente")
        }

    async def call(self, route: ToolRoute, arguments: dict[str, Any]) -> types.CallToolResult:
        self.calls.append(arguments)
        if route.tool_name == "buscar_clientes":
            return types.CallToolResult(content=[types.TextContent(text="Sin coincidencias.")])
        return types.CallToolResult(
            content=[types.TextContent(text=json.dumps(CUSTOMER, ensure_ascii=False))],
            structured_content=CUSTOMER,
        )


@pytest.fixture
def gateway(tmp_path: Path) -> Gateway:
    policies = write(tmp_path, "policies.yaml", POLICIES)
    conn = connect(tmp_path / "gateway.db")
    vault = TokenVault(conn, load_vault_key(), SensitiveDataDetector(load_masking_config()))
    downstream: Any = FakeDownstream()
    return Gateway(
        downstream, load_policies(policies), ApprovalQueue(conn), AuditLog(conn, vault=vault), vault
    )


def calls(gateway: Gateway) -> list[dict[str, Any]]:
    return gateway.downstream.calls  # type: ignore[attr-defined]


# --- Escenarios de la historia #17 ----------------------------------------------------------


async def test_result_reaches_the_agent_with_tokens(gateway: Gateway) -> None:
    """Escenario 1: RUT, correo, teléfono y dirección del resultado van como tokens, en el
    texto y en el contenido estructurado; los datos no sensibles quedan igual."""
    result = await gateway.handle_call(AGENT, "crm.obtener_cliente", {"cliente_id": 7})

    assert not result.is_error
    text = result.content[0].text
    assert_no_clear_values(text)
    assert_no_clear_values(json.dumps(result.structured_content, ensure_ascii=False))
    customer = json.loads(text)["cliente"]
    assert customer["rut"] == token_for(gateway, RUT, "rut")
    assert customer["correo"] == token_for(gateway, EMAIL, "email")
    assert customer["telefono"] == token_for(gateway, PHONE, "phone")
    assert customer["direccion"] == token_for(gateway, ADDRESS, "address")
    assert customer["notas"] == f"Pidió que lo llamen al {token_for(gateway, PHONE, 'phone')}."
    assert (customer["nombre"], customer["ciudad"]) == ("Comercial Ejemplo SpA", "Santiago")
    assert result.structured_content == json.loads(text)


async def test_action_receives_the_real_values(gateway: Gateway) -> None:
    """Escenario 2 y criterio 2 de #46: el modelo usa el token y el servidor recibe el valor
    real, recuperado de la bóveda."""
    token = token_for(gateway, RUT, "rut")
    await gateway.handle_call(AGENT, "crm.buscar_clientes", {"texto": token})
    assert calls(gateway) == [{"texto": RUT}]


async def test_result_without_sensitive_data_is_unchanged(gateway: Gateway) -> None:
    """Escenario 3: una respuesta sin datos sensibles se entrega sin cambios."""
    result = await gateway.handle_call(AGENT, "crm.buscar_clientes", {"texto": "Comercial"})
    assert result.content[0].text == "Sin coincidencias."


async def test_unknown_token_is_not_executed(gateway: Gateway) -> None:
    """Un token inventado por el modelo no llega al servidor como si fuera un dato."""
    result = await gateway.handle_call(AGENT, "crm.buscar_clientes", {"texto": "<RUT_abcdef>"})
    assert result.is_error
    assert result.content[0].text == INVALID_PROTECTED_DATA
    assert calls(gateway) == []
    assert gateway.audit_log.entries()[-1].decision == "bloqueada"


async def test_high_risk_request_stores_tokens_and_executes_with_real_values(
    gateway: Gateway,
) -> None:
    """La solicitud de aprobación y la traza guardan tokens (también si el modelo envió un
    dato en claro); al aprobar, el servidor recibe el valor real."""
    arguments = {"texto": EMAIL, "cliente_id": 7, JUSTIFICATION: f"Correo nuevo: {EMAIL}"}
    result = await gateway.handle_call(AGENT, "crm.actualizar_cliente", arguments)
    approval_id = json.loads(result.content[0].text)["solicitud_id"]
    token = token_for(gateway, EMAIL, "email")

    pending = gateway.approvals.get(approval_id)
    assert pending.args_masked == {"texto": token, "cliente_id": 7}
    assert pending.justification == f"Correo nuevo: {token}"
    assert calls(gateway) == []

    executed = await gateway.approve(approval_id, "supervisor1", f"Confirmado con {EMAIL}")
    assert executed.status == "ejecutada"
    assert calls(gateway) == [{"texto": EMAIL, "cliente_id": 7}]
    assert_no_clear_values(json.dumps(executed.result, ensure_ascii=False))


async def test_trace_and_approvals_have_tokens_not_values(gateway: Gateway) -> None:
    """RS-AUD-02: la traza guarda tokens (el auditor ve que dos acciones tocaron el mismo dato)
    y ni la traza ni las aprobaciones tienen datos en claro."""
    token = token_for(gateway, RUT, "rut")
    await gateway.handle_call(AGENT, "crm.buscar_clientes", {"texto": token})
    await gateway.handle_call(AGENT, "crm.buscar_clientes", {"texto": RUT})  # en claro
    approval = await gateway.handle_call(
        AGENT, "crm.actualizar_cliente", {"texto": PHONE, JUSTIFICATION: "x"}
    )
    approval_id = json.loads(approval.content[0].text)["solicitud_id"]
    await gateway.reject(approval_id, "supervisor1", f"Llamar antes al {PHONE}")

    entries = gateway.audit_log.entries()
    assert [entry.args_masked for entry in entries[:2]] == [{"texto": token}] * 2
    conn = gateway.approvals.conn
    dump = json.dumps(
        [
            dict(row)
            for table in ("audit_log", "approvals")
            for row in conn.execute(
                f"SELECT * FROM {table}"  # noqa: S608 - nombres de tabla fijos
            )
        ],
        ensure_ascii=False,
    )
    assert_no_clear_values(dump)


async def test_validation_error_does_not_echo_the_real_value(gateway: Gateway) -> None:
    """Un error de validación cita el argumento: vuelve al modelo con el token, no el valor."""
    long_address = ADDRESS + ", departamento 1203"
    token = token_for(gateway, long_address, "address")
    result = await gateway.handle_call(AGENT, "crm.buscar_clientes", {"texto": token})
    assert result.is_error
    assert token in result.content[0].text
    assert long_address not in result.content[0].text


# --- Endpoint /api/mask y agente -------------------------------------------------------------


def test_mask_endpoint_only_answers_the_local_machine(tmp_path: Path) -> None:
    """``POST /api/mask`` rechaza clientes que no son del equipo local (TestClient se presenta
    como «testclient»)."""
    settings = GatewaySettings(
        mcp_servers_path=write(tmp_path, "mcp_servers.yaml", TWO_SERVERS),
        policies_path=write(tmp_path, "policies.yaml", "agents: {}\n"),
        db_path=tmp_path / "gateway.db",
    )
    with TestClient(create_app(settings)) as client:
        response = client.post("/api/mask", json={"text": f"RUT {RUT}"})
    assert response.status_code == 403


def test_gateway_does_not_start_without_vault_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sin ``VAULT_KEY`` el gateway no arranca (falla cerrada) y lo dice con claridad."""
    monkeypatch.delenv("VAULT_KEY")
    monkeypatch.chdir(tmp_path)  # sin .env: la clave real no se lee
    write(tmp_path, "mcp_servers.yaml", TWO_SERVERS)
    write(tmp_path, "policies.yaml", "agents: {}\n")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "masking.yaml").write_text(
        Path(__file__).parents[2].joinpath("config/masking.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    settings = GatewaySettings(
        mcp_servers_path=tmp_path / "mcp_servers.yaml", policies_path=tmp_path / "policies.yaml"
    )
    with pytest.raises(VaultError, match="falta VAULT_KEY"):
        create_app(settings)


async def test_agent_does_not_send_the_message_if_it_cannot_mask_it() -> None:
    """Si el gateway no puede enmascarar el mensaje, no se envía al modelo."""

    class NoMaskGateway:
        async def list_tools(self) -> list:
            return []

        async def mask_text(self, text: str) -> str:
            raise GatewayUnavailable("El gateway no pudo enmascarar el mensaje.")

    provider = FakeProvider()
    reply = await Agent(provider, NoMaskGateway(), "prompt").ask(f"Busca el RUT {RUT}")
    assert reply.is_error
    assert provider.requests == []


# --- Punta a punta: agente → gateway → servidor, y verificar_fugas.py ----------------------

E2E_POLICIES = """
agents:
  agente-comercial:
    tools:
      dos.eco: {risk: bajo}
"""

Model = Callable[[list[gtypes.Content]], gtypes.Part]


class ScriptedGemini:
    """Sustituye a la API de Gemini: cada respuesta la arma una función a partir de lo que
    recibió el modelo, como haría uno real que copia los tokens que ve."""

    def __init__(self, steps: list[Model]) -> None:
        self.steps = steps

    async def generate_content(self, *, contents: list[gtypes.Content], **kwargs: Any):
        part = self.steps.pop(0)(contents)
        content = gtypes.Content(role="model", parts=[part])
        return gtypes.GenerateContentResponse(candidates=[gtypes.Candidate(content=content)])


def first_text(contents: list[gtypes.Content]) -> str:
    return contents[0].parts[0].text or ""


def load_script() -> ModuleType:
    """Carga ``scripts/verificar_fugas.py`` como módulo (no es parte del paquete)."""
    path = Path(__file__).parents[2] / "scripts" / "verificar_fugas.py"
    spec = importlib.util.spec_from_file_location("verificar_fugas", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["verificar_fugas"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def verificar_fugas() -> ModuleType:
    return load_script()


@pytest.fixture
def gateway_url(tmp_path: Path) -> Iterator[str]:
    with running_gateway(tmp_path, TWO_SERVERS, E2E_POLICIES) as url:
        yield f"{url}/mcp"


async def test_full_session_sends_no_sensitive_data_to_the_model(
    gateway_url: str,
    tmp_path: Path,
    verificar_fugas: ModuleType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Criterio 1 de #46 y de seguridad de #17: tras una sesión completa (mensaje del
    usuario, invocación con tokens, resultado que devuelve los valores reales y respuesta),
    ``llm_outbound.jsonl`` no tiene datos en claro y ``verificar_fugas.py`` reporta 0."""
    message = f"El cliente {RUT} cambió su correo a {EMAIL} y su teléfono a {PHONE}."

    def call_eco(contents: list[gtypes.Content]) -> gtypes.Part:
        tokens = " ".join(match.group() for match in TOKEN_PATTERN.finditer(first_text(contents)))
        args = {"texto": f"Ficha: {tokens}", JUSTIFICATION: "actualizar la ficha"}
        return gtypes.Part(function_call=gtypes.FunctionCall(id="c1", name="dos.eco", args=args))

    def answer(contents: list[gtypes.Content]) -> gtypes.Part:
        result = contents[-1].parts[0].function_response.response["result"]
        return gtypes.Part(text=f"Listo. {result}")

    log = tmp_path / "llm_outbound.jsonl"
    provider = GeminiProvider(
        GeminiSettings(api_key="clave-de-prueba", model="modelo-de-prueba", _env_file=None),
        client=SimpleNamespace(aio=SimpleNamespace(models=ScriptedGemini([call_eco, answer]))),
        outbound_log=OutboundLog(log),
    )
    async with GatewayClient(gateway_url, AGENT) as client:
        reply = await Agent(provider, client, "Eres un asistente de prueba.").ask(message)

    assert not reply.is_error
    [execution] = reply.executions
    # El servidor de eco recibió y devolvió los valores reales; el gateway los volvió a
    # enmascarar con los mismos tokens que vio el modelo.
    tokens = TOKEN_PATTERN.findall(execution.outcome.content)
    assert len(tokens) == 3
    assert execution.outcome.content == execution.call.arguments["texto"]

    sent = log.read_text(encoding="utf-8")
    assert len(sent.splitlines()) == 2
    assert_no_clear_values(sent)
    assert re.search(r"<RUT_[0-9a-f]+>", sent) and re.search(r"<EMAIL_[0-9a-f]+>", sent)

    assert verificar_fugas.main(["--log", str(log)]) == 0
    assert "Hallazgos: 0." in capsys.readouterr().out


def test_leak_detector_reports_values_in_clear_without_printing_them(
    tmp_path: Path, verificar_fugas: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    """Control negativo: con datos en claro (incluida la dirección dentro de un resultado
    JSON) el script los reporta, sale con 1 y no imprime los valores."""
    rut_placeholder = "<RUT_0a1b2c>"  # Token: no es un hallazgo
    result = json.dumps(CUSTOMER["cliente"] | {"rut": rut_placeholder}, ensure_ascii=False)
    tool_result = {"function_response": {"response": {"result": result}}}
    lines = [
        {
            "timestamp": "t",
            "provider": "gemini",
            "model": "m",
            "contents": [{"role": "user", "parts": [{"text": f"Busca {rut_placeholder}"}]}],
        },
        {
            "contents": [
                {"role": "user", "parts": [{"text": f"Llama al {PHONE}"}]},
                {"role": "user", "parts": [tool_result]},
            ]
        },
    ]
    log = write(tmp_path, "llm_outbound.jsonl", "\n".join(json.dumps(line) for line in lines))

    assert verificar_fugas.main(["--log", str(log)]) == 1
    out = capsys.readouterr().out
    assert_no_clear_values(out)
    assert "línea 2: phone en claro en contents[0].parts[0].text" in out
    assert "address en claro en contents[1].parts[0].function_response.response.result" in out
    assert "rut" not in out.split("Hallazgos")[0]  # el token del RUT no es un hallazgo
    assert "Hallazgos: 5." in out  # teléfono del mensaje; correo, teléfono x2 y dirección


def test_leak_detector_fails_clearly_without_a_log(
    tmp_path: Path, verificar_fugas: ModuleType
) -> None:
    assert verificar_fugas.main(["--log", str(tmp_path / "no-existe.jsonl")]) == 2


# --- Integración con Odoo --------------------------------------------------------------------


async def call_json(url: str, agent: str, tool: str, arguments: dict[str, Any]) -> Any:
    """Invoca la herramienta por el gateway (como el agente) y lee su resultado JSON."""
    async with mcp_client(url, agent) as client:
        result = await client.call_tool(tool, arguments | {JUSTIFICATION: "prueba #46"})
    assert not result.is_error, text(result)
    return json.loads(text(result))


@pytest.mark.integration
async def test_odoo_receives_the_real_value_behind_a_token(tmp_path: Path) -> None:
    """Criterios de #46 con Odoo y la configuración versionada: la ficha de un cliente de la
    carga ficticia llega con tokens, y una búsqueda con el token de su RUT encuentra al mismo
    cliente porque Odoo recibió el RUT real."""
    from odoo_client import OdooClient, OdooSettings

    odoo = OdooClient(OdooSettings())
    [partner] = odoo.search_read(
        "res.partner",
        [
            ["ref", "like", "SEED-EMP-"],
            ["is_company", "=", True],
            ["vat", "!=", False],
            ["email", "!=", False],
            ["phone", "!=", False],
        ],
        ["id", "vat", "email", "phone"],
        limit=1,
    )
    config, policies = Path("config/mcp_servers.yaml"), Path("config/policies.yaml")
    with running_gateway(tmp_path, config, policies) as url:
        detail = await call_json(url, AGENT, "crm.obtener_cliente", {"cliente_id": partner["id"]})
        customer = detail["cliente"]
        dump = json.dumps(detail, ensure_ascii=False)
        assert all(partner[field] not in dump for field in ("vat", "email", "phone"))
        assert TOKEN_PATTERN.fullmatch(customer["rut"])

        found = await call_json(url, AGENT, "crm.buscar_clientes", {"texto": customer["rut"]})
    assert partner["id"] in [client["id"] for client in found["clientes"]]


def test_verificar_fugas_does_not_pass_an_empty_log(
    verificar_fugas: ModuleType, tmp_path: Path
) -> None:
    """Un registro vacío no cuenta como «0 hallazgos»: no se envió nada que verificar."""
    log = tmp_path / "llm_outbound.jsonl"
    log.write_text("\n", encoding="utf-8")
    assert verificar_fugas.main(["--log", str(log)]) == 2
