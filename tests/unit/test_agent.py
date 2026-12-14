"""Pruebas del agente CLI (#34).

Usan ``FakeProvider`` (sin red ni cuota) y un **gateway real** con servidores de ejemplo, de
modo que cada invocación recorre el mismo camino que en producción: agente → gateway
(políticas) → servidor MCP.
"""

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.genai import types as gtypes

from agent.__main__ import format_reply, run_console
from agent.core import LIMIT_MESSAGE, Agent, AgentReply
from agent.gateway_client import GatewayClient, GatewayUnavailable
from agent.providers import LLMResponse, OutboundLog, ToolCall, ToolResultMessage
from agent.providers.fake import FakeProvider
from agent.providers.gemini import GeminiProvider, GeminiSettings
from agent.settings import AgentSettings
from gateway.app import NOT_ALLOWED
from gateway_support import TWO_SERVERS, free_port, running_gateway

POLICIES = """
agents:
  agente-comercial:
    tools:
      uno.ping: {risk: bajo}
      dos.eco: {risk: medio}
  agente-consulta:
    tools:
      uno.ping: {risk: bajo}
"""
PROMPT = "Eres un asistente de prueba."


def eco(texto: str, call_id: str = "c1") -> ToolCall:
    return ToolCall("dos.eco", {"texto": texto, "justificacion": "prueba"}, call_id)


def answer(text: str) -> LLMResponse:
    return LLMResponse(text=text)


@pytest.fixture
def gateway_url(tmp_path: Path) -> Iterator[str]:
    with running_gateway(tmp_path, TWO_SERVERS, POLICIES) as url:
        yield f"{url}/mcp"


async def test_conversation_invokes_a_tool_through_the_gateway(gateway_url: str) -> None:
    """Criterio 1 de #34: una conversación de prueba invoca una herramienta por el gateway."""
    provider = FakeProvider([LLMResponse(tool_calls=(eco("hola"),)), answer("Dijo hola.")])
    async with GatewayClient(gateway_url, "agente-comercial") as gateway:
        reply = await Agent(provider, gateway, PROMPT).ask("repite hola")

    assert (reply.text, reply.is_error) == ("Dijo hola.", False)
    [execution] = reply.executions
    assert execution.call.name == "dos.eco"
    assert (execution.outcome.content, execution.outcome.risk) == ("hola", "medio")
    # El resultado del gateway vuelve al modelo en la segunda solicitud.
    second = provider.requests[1]
    assert second.messages[-1] == ToolResultMessage(call=eco("hola"), content="hola")
    assert second.system == PROMPT


async def test_model_only_sees_tools_the_gateway_exposes(gateway_url: str) -> None:
    """Escenario 1 de #10: el agente lista solo lo que el gateway le expone."""
    provider = FakeProvider([answer("ok")])
    async with GatewayClient(gateway_url, "agente-consulta") as gateway:
        await Agent(provider, gateway, PROMPT).ask("hola")
    assert [tool.name for tool in provider.requests[0].tools] == [
        "gobernanza.consultar_solicitud",
        "uno.ping",
    ]


async def test_blocked_tool_result_goes_back_to_the_model(gateway_url: str) -> None:
    """Si el gateway bloquea, el modelo recibe el bloqueo y puede explicarlo al usuario."""
    provider = FakeProvider([LLMResponse(tool_calls=(eco("x"),)), answer("No tengo permiso.")])
    async with GatewayClient(gateway_url, "agente-consulta") as gateway:
        reply = await Agent(provider, gateway, PROMPT).ask("repite x")
    assert reply.executions[0].outcome.is_error
    result = provider.requests[1].messages[-1]
    assert (result.is_error, result.content) == (True, NOT_ALLOWED)
    assert reply.text == "No tengo permiso."


async def test_tool_iterations_are_limited(gateway_url: str) -> None:
    """Límite de rondas por turno: un modelo que siempre invoca herramientas se detiene."""
    provider = FakeProvider(LLMResponse(tool_calls=(eco("x", f"c{i}"),)) for i in range(10))
    async with GatewayClient(gateway_url, "agente-comercial") as gateway:
        agent = Agent(provider, gateway, PROMPT, max_tool_iterations=3)
        reply = await agent.ask("bucle")
    assert reply.is_error
    assert reply.text == LIMIT_MESSAGE.format(limit=3)
    assert len(provider.requests) == 3
    assert len(reply.executions) == 3


async def test_provider_error_leaves_history_consistent(gateway_url: str) -> None:
    """Escenario 3 de #10: si el proveedor falla a mitad del turno, se muestra un error claro
    y el historial queda como antes del mensaje."""
    provider = FakeProvider([answer("primera"), LLMResponse(tool_calls=(eco("a"),))])
    async with GatewayClient(gateway_url, "agente-comercial") as gateway:
        agent = Agent(provider, gateway, PROMPT)
        await agent.ask("uno")
        before = list(agent.history)
        # La segunda respuesta invoca una herramienta y luego el proveedor se queda sin
        # respuestas: falla después de haber ejecutado algo.
        reply = await agent.ask("dos")
    assert reply.is_error
    assert "no quedan respuestas" in reply.text
    assert agent.history == before


async def test_unreachable_gateway_gives_clear_error() -> None:
    url = f"http://127.0.0.1:{free_port()}/mcp"
    with pytest.raises(GatewayUnavailable, match="No se pudo conectar con el gateway"):
        async with GatewayClient(url, "agente-comercial", timeout=2):
            pass


class FakeGeminiModels:
    """Cliente de Gemini falso: invoca uno.ping y luego responde con texto."""

    def __init__(self) -> None:
        self.responses = [
            gtypes.Part(function_call=gtypes.FunctionCall(id="p1", name="uno.ping", args={})),
            gtypes.Part(text="El servidor respondió pong."),
        ]

    async def generate_content(self, **kwargs):
        part = self.responses.pop(0)
        content = gtypes.Content(role="model", parts=[part])
        return gtypes.GenerateContentResponse(candidates=[gtypes.Candidate(content=content)])


async def test_everything_sent_to_the_model_is_logged(gateway_url: str, tmp_path: Path) -> None:
    """Criterio 2 de #34: logs/llm_outbound.jsonl contiene todo lo enviado al modelo, en
    cada solicitud del turno (mensaje del usuario y resultado de la herramienta)."""
    log = tmp_path / "llm_outbound.jsonl"
    provider = GeminiProvider(
        GeminiSettings(api_key="clave-de-prueba", model="modelo-de-prueba", _env_file=None),
        client=SimpleNamespace(aio=SimpleNamespace(models=FakeGeminiModels())),
        outbound_log=OutboundLog(log),
    )
    async with GatewayClient(gateway_url, "agente-comercial") as gateway:
        reply = await Agent(provider, gateway, PROMPT).ask("¿está vivo el servidor?")

    assert reply.text == "El servidor respondió pong."
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 2  # una línea por solicitud al modelo
    assert all(entry["system"] == PROMPT and entry["timestamp"] for entry in entries)
    assert entries[0]["contents"][0]["parts"][0]["text"] == "¿está vivo el servidor?"
    assert sorted(entries[0]["tools"]) == ["dos.eco", "gobernanza.consultar_solicitud", "uno.ping"]
    last = entries[1]["contents"][-1]["parts"][0]["function_response"]
    assert last["response"] == {"result": "pong"}


async def test_console_shows_tools_and_answers(gateway_url: str) -> None:
    provider = FakeProvider([LLMResponse(tool_calls=(eco("hola"),)), answer("Listo.")])
    inputs = iter(["/herramientas", "", "repite hola", "/salir", "no se lee"])
    output: list[str] = []

    async def read(prompt: str) -> str:
        return next(inputs)

    async with GatewayClient(gateway_url, "agente-comercial") as gateway:
        await run_console(Agent(provider, gateway, PROMPT), read, output.append)

    assert "dos.eco: Devuelve el texto recibido." in output[1]
    assert output[2] == "  → dos.eco (riesgo medio, revisión sugerida)\nagente> Listo."
    assert next(inputs) == "no se lee"  # /salir terminó el bucle


async def test_console_ends_with_ctrl_d() -> None:
    async def read(prompt: str) -> str:
        raise EOFError

    output: list[str] = []
    await run_console(Agent(FakeProvider(), None, PROMPT), read, output.append)
    assert len(output) == 1


def test_error_reply_is_marked() -> None:
    assert format_reply(AgentReply("sin cuota", is_error=True)) == "error> sin cuota"


def test_agent_only_knows_the_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seguridad de #10: la configuración del agente solo conoce la dirección del gateway."""
    monkeypatch.setenv("ODOO_URL", "http://localhost:8069")
    settings = AgentSettings(_env_file=None)
    assert settings.gateway_url == "http://127.0.0.1:8080/mcp"
    assert not any("odoo" in name for name in AgentSettings.model_fields)
    assert "odoo" not in settings.model_dump_json().lower()


def test_provider_comes_from_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Escenario 2 de #10: el proveedor se elige por configuración (LLM_PROVIDER)."""
    monkeypatch.setenv("LLM_PROVIDER", "otro")
    assert AgentSettings(_env_file=None).llm_provider == "otro"


async def test_user_message_is_not_kept_after_gateway_failure() -> None:
    """Si el gateway no responde al listar herramientas, el mensaje no queda a medias."""

    class DownGateway:
        async def list_tools(self):
            raise GatewayUnavailable("El gateway no respondió al listar herramientas.")

    agent = Agent(FakeProvider([answer("x")]), DownGateway(), PROMPT)
    reply = await agent.ask("hola")
    assert (reply.is_error, agent.history) == (True, [])
    assert "gateway no respondió" in reply.text
