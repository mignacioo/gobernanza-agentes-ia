"""Pruebas de los proveedores de modelo (#33). No usan red ni consumen cuota."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import errors
from google.genai import types as gtypes

from agent.providers import (
    AssistantMessage,
    LLMError,
    LLMRateLimitError,
    LLMResponse,
    OutboundLog,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    UserMessage,
    create_provider,
)
from agent.providers.fake import FakeProvider
from agent.providers.gemini import (
    GeminiProvider,
    GeminiSettings,
    from_gemini_response,
    to_gemini_content,
    to_gemini_tool,
)

# Esquema como el que publica el gateway para una herramienta MCP.
BUSCAR = ToolSpec(
    name="crm.buscar_clientes",
    description="Busca clientes por nombre o RUT.",
    input_schema={
        "type": "object",
        "properties": {
            "texto": {"type": "string", "title": "Texto"},
            "justificacion": {"type": "string"},
        },
        "required": ["texto"],
    },
)
CALL = ToolCall(name="crm.buscar_clientes", arguments={"texto": "Rojas"}, id="c1")


# --- FakeProvider -----------------------------------------------------------------------


async def test_fake_provider_returns_scripted_responses_and_records_requests() -> None:
    """Criterio de #33: con FakeProvider las pruebas pasan sin red."""
    fake = FakeProvider([LLMResponse(tool_calls=(CALL,)), LLMResponse(text="Listo")])
    first = await fake.generate([UserMessage("busca a Rojas")], [BUSCAR], system="Eres…")
    second = await fake.generate([UserMessage("y?")], [])

    assert first.tool_calls == (CALL,)
    assert second.text == "Listo"
    assert fake.requests[0].tools == (BUSCAR,)
    assert fake.requests[0].system == "Eres…"
    with pytest.raises(LLMError, match="no quedan respuestas"):
        await fake.generate([], [])


def test_response_to_message_keeps_raw_for_next_turn() -> None:
    raw = object()
    message = LLMResponse(text="hola", tool_calls=(CALL,), raw=raw).to_message()
    assert message == AssistantMessage(text="hola", tool_calls=(CALL,))
    assert message.raw is raw


# --- Conversión a Gemini ----------------------------------------------------------------


def test_mcp_tool_becomes_function_declaration_with_its_json_schema() -> None:
    tool = to_gemini_tool([BUSCAR, ToolSpec("uno.ping", "Ping", {})])
    first, second = tool.function_declarations
    assert first.name == "crm.buscar_clientes"
    assert first.description == "Busca clientes por nombre o RUT."
    assert first.parameters_json_schema == dict(BUSCAR.input_schema)
    assert second.parameters_json_schema == {"type": "object"}


def test_messages_are_converted_to_gemini_contents() -> None:
    user = to_gemini_content(UserMessage("busca a Rojas"))
    model = to_gemini_content(AssistantMessage(text="Busco.", tool_calls=(CALL,)))
    result = to_gemini_content(ToolResultMessage(call=CALL, content='[{"id": 7}]'))
    error = to_gemini_content(ToolResultMessage(call=CALL, content="no disponible", is_error=True))

    assert (user.role, user.parts[0].text) == ("user", "busca a Rojas")
    assert model.role == "model"
    assert model.parts[0].text == "Busco."
    assert model.parts[1].function_call.name == "crm.buscar_clientes"
    assert model.parts[1].function_call.args == {"texto": "Rojas"}
    assert result.parts[0].function_response.response == {"result": '[{"id": 7}]'}
    assert result.parts[0].function_response.id == "c1"
    assert error.parts[0].function_response.response == {"error": "no disponible"}


def test_assistant_raw_content_is_sent_back_unchanged() -> None:
    """Conserva la firma de razonamiento (thought_signature) que exige Gemini."""
    raw = gtypes.Content(
        role="model",
        parts=[gtypes.Part(function_call=gtypes.FunctionCall(name="x"), thought_signature=b"s")],
    )
    assert to_gemini_content(AssistantMessage(raw=raw)) is raw


def gemini_response(*parts: gtypes.Part, finish: str = "STOP") -> gtypes.GenerateContentResponse:
    content = gtypes.Content(role="model", parts=list(parts)) if parts else None
    return gtypes.GenerateContentResponse(
        candidates=[gtypes.Candidate(content=content, finish_reason=finish)]
    )


def test_response_with_text_and_tool_call() -> None:
    """Una respuesta de Gemini se convierte en una invocación bien formada."""
    response = gemini_response(
        gtypes.Part(text="pensando…", thought=True),
        gtypes.Part(text="Voy a buscar."),
        gtypes.Part(
            function_call=gtypes.FunctionCall(
                id="c9", name="crm.buscar_clientes", args={"texto": "Rojas"}
            )
        ),
    )
    result = from_gemini_response(response)
    assert result.text == "Voy a buscar."  # el razonamiento interno no se muestra
    assert result.tool_calls == (
        ToolCall(name="crm.buscar_clientes", arguments={"texto": "Rojas"}, id="c9"),
    )
    assert result.raw is response.candidates[0].content


def test_empty_response_raises_llm_error() -> None:
    with pytest.raises(LLMError, match="no devolvió contenido"):
        from_gemini_response(gemini_response(finish="SAFETY"))


# --- GeminiProvider con un cliente falso (sin red) --------------------------------------


class FakeModels:
    """Imita ``client.aio.models``: devuelve o lanza lo indicado y guarda las llamadas."""

    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = outcomes
        self.calls: list[dict[str, Any]] = []

    async def generate_content(self, **kwargs: Any) -> gtypes.GenerateContentResponse:
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def make_provider(tmp_path: Path, outcomes: list[Any]) -> tuple[GeminiProvider, FakeModels, list]:
    models = FakeModels(outcomes)
    waits: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)

    provider = GeminiProvider(
        GeminiSettings(api_key="clave-de-prueba", model="modelo-de-prueba", _env_file=None),
        client=SimpleNamespace(aio=SimpleNamespace(models=models)),
        outbound_log=OutboundLog(tmp_path / "llm_outbound.jsonl"),
        sleep=fake_sleep,
    )
    return provider, models, waits


def api_error(code: int, message: str = "x") -> errors.APIError:
    return errors.APIError(code, {"error": {"code": code, "message": message, "status": "X"}})


OK = gemini_response(gtypes.Part(function_call=gtypes.FunctionCall(name="crm.buscar_clientes")))


async def test_request_disables_automatic_calls_and_logs_everything_sent(tmp_path: Path) -> None:
    provider, models, _ = make_provider(tmp_path, [OK])
    await provider.generate([UserMessage("busca a <RUT_7f3a>")], [BUSCAR], system="Eres…")

    call = models.calls[0]
    assert call["model"] == "modelo-de-prueba"
    config: gtypes.GenerateContentConfig = call["config"]
    # El modelo solo propone; el agente envía la invocación al gateway (RS-GW-01).
    assert config.automatic_function_calling.disable is True
    assert config.tools[0].function_declarations[0].name == "crm.buscar_clientes"
    assert config.system_instruction == "Eres…"

    # RS-DAT-02: lo enviado queda en logs/llm_outbound.jsonl.
    lines = (tmp_path / "llm_outbound.jsonl").read_text(encoding="utf-8").splitlines()
    entry = json.loads(lines[0])
    assert (entry["provider"], entry["model"]) == ("gemini", "modelo-de-prueba")
    assert entry["contents"][0]["parts"][0]["text"] == "busca a <RUT_7f3a>"
    assert entry["tools"] == ["crm.buscar_clientes"]
    assert "clave-de-prueba" not in lines[0]


async def test_rate_limit_is_retried_with_exponential_backoff(tmp_path: Path) -> None:
    provider, models, waits = make_provider(tmp_path, [api_error(429), api_error(503), OK])
    result = await provider.generate([UserMessage("hola")], [BUSCAR])
    assert result.tool_calls[0].name == "crm.buscar_clientes"
    assert waits == [2.0, 4.0]
    assert len(models.calls) == 3


async def test_rate_limit_exhausted_gives_clear_message(tmp_path: Path) -> None:
    provider, models, waits = make_provider(tmp_path, [api_error(429)] * 4)
    with pytest.raises(LLMRateLimitError, match="límite de uso del plan"):
        await provider.generate([UserMessage("hola")], [])
    assert waits == [2.0, 4.0, 8.0]


async def test_client_error_is_not_retried(tmp_path: Path) -> None:
    provider, models, waits = make_provider(tmp_path, [api_error(400)])
    with pytest.raises(LLMError, match=r"Gemini respondió con un error \(400\)"):
        await provider.generate([UserMessage("hola")], [])
    assert (len(models.calls), waits) == (1, [])


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (api_error(400, "API key not valid. Please pass a valid API key."), "GEMINI_API_KEY"),
        (api_error(403), "GEMINI_API_KEY"),
        (api_error(404), "modelo modelo-de-prueba: revisa GEMINI_MODEL"),
    ],
)
async def test_configuration_errors_say_what_to_check(
    tmp_path: Path, error: errors.APIError, message: str
) -> None:
    """Escenario 3 de #10: una clave inválida o un modelo inexistente dan un error claro."""
    provider, _, _ = make_provider(tmp_path, [error])
    with pytest.raises(LLMError, match=message):
        await provider.generate([UserMessage("hola")], [])


# --- Selección de proveedor -------------------------------------------------------------


def test_create_provider_selects_gemini(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "clave-de-prueba")
    monkeypatch.setenv("GEMINI_MODEL", "modelo-de-prueba")
    provider = create_provider()
    assert isinstance(provider, GeminiProvider)
    assert provider.settings.model == "modelo-de-prueba"


def test_create_provider_rejects_unknown_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "otro")
    with pytest.raises(LLMError, match="LLM_PROVIDER=otro no es válido"):
        create_provider()


def test_missing_gemini_configuration_gives_clear_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", " ")
    monkeypatch.setenv("GEMINI_MODEL", "modelo-de-prueba")
    with pytest.raises(LLMError, match="Configura GEMINI_API_KEY en .env"):
        create_provider("gemini")
