"""Proveedor Gemini con el SDK ``google-genai`` y *function calling*.

- El modelo se elige con ``GEMINI_MODEL`` (debe admitir invocación de herramientas en tu
  plan) y la clave con ``GEMINI_API_KEY``, ambas en ``.env``.
- La invocación automática de funciones del SDK está **desactivada**: el modelo solo
  *propone* invocaciones y el agente las envía al gateway, que decide (RS-GW-01).
- Ante límites de tasa (429) o indisponibilidad (503) reintenta con espera exponencial; si se
  agotan los intentos, lanza ``LLMRateLimitError`` o ``LLMError`` con un mensaje claro.
- Todo lo que se envía queda en ``logs/llm_outbound.jsonl`` (RS-DAT-02).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from google import genai
from google.genai import errors
from google.genai import types as gtypes
from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from agent.providers.base import (
    AssistantMessage,
    LLMError,
    LLMRateLimitError,
    LLMResponse,
    Message,
    OutboundLog,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    UserMessage,
)

logger = logging.getLogger(__name__)

RETRYABLE_CODES = {429, 500, 503}
RATE_LIMIT_MESSAGE = (
    "Gemini rechazó la solicitud por límite de uso del plan (429). Espera un minuto e "
    "inténtalo de nuevo, o revisa la cuota de tu API key."
)


class GeminiSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GEMINI_", env_file=".env", extra="ignore")

    api_key: SecretStr
    model: str = Field(min_length=1)
    max_retries: int = Field(3, ge=0, le=6)
    initial_backoff: float = Field(2.0, gt=0)  # segundos; se duplica en cada reintento
    temperature: float = Field(0.0, ge=0, le=2)

    @field_validator("api_key")
    @classmethod
    def not_empty(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("no puede estar vacía")
        return value


def load_gemini_settings() -> GeminiSettings:
    """Lee la configuración; ``LLMError`` legible si falta la clave o el modelo en ``.env``."""
    try:
        return GeminiSettings()
    except ValidationError as exc:
        fields = ", ".join(f"GEMINI_{str(e['loc'][0]).upper()}" for e in exc.errors())
        raise LLMError(f"Configura {fields} en .env (ver .env.example).") from exc


class GeminiProvider:
    """Implementación de ``LLMProvider`` para Gemini."""

    name = "gemini"

    def __init__(
        self,
        settings: GeminiSettings | None = None,
        *,
        client: genai.Client | None = None,
        outbound_log: OutboundLog | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.settings = settings or load_gemini_settings()
        self._client = client or genai.Client(api_key=self.settings.api_key.get_secret_value())
        self._log = outbound_log or OutboundLog()
        self._sleep = sleep

    async def generate(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
        *,
        system: str | None = None,
    ) -> LLMResponse:
        contents = [to_gemini_content(message) for message in messages]
        config = gtypes.GenerateContentConfig(
            system_instruction=system,
            temperature=self.settings.temperature,
            tools=[to_gemini_tool(tools)] if tools else None,
            automatic_function_calling=gtypes.AutomaticFunctionCallingConfig(disable=True),
        )
        self._log.record(
            self.name,
            self.settings.model,
            {
                "system": system,
                "contents": [c.model_dump(mode="json", exclude_none=True) for c in contents],
                "tools": [tool.name for tool in tools],
            },
        )
        response = await self._generate_with_retries(contents, config)
        return from_gemini_response(response)

    async def _generate_with_retries(
        self, contents: list[gtypes.Content], config: gtypes.GenerateContentConfig
    ) -> gtypes.GenerateContentResponse:
        for attempt in range(self.settings.max_retries + 1):
            try:
                return await self._client.aio.models.generate_content(
                    model=self.settings.model, contents=contents, config=config
                )
            except errors.APIError as exc:
                if exc.code in RETRYABLE_CODES and attempt < self.settings.max_retries:
                    wait = self.settings.initial_backoff * 2**attempt
                    logger.warning("Gemini respondió %s; reintento en %.0f s", exc.code, wait)
                    await self._sleep(wait)
                    continue
                if exc.code == 429:
                    raise LLMRateLimitError(RATE_LIMIT_MESSAGE) from exc
                raise LLMError(describe_api_error(exc, self.settings.model)) from exc
        raise AssertionError("inalcanzable")  # pragma: no cover


def describe_api_error(exc: errors.APIError, model: str) -> str:
    """Mensaje para el usuario; los errores de configuración dicen qué revisar en .env."""
    if exc.code in (401, 403) or "API key" in (exc.message or ""):
        return "Gemini rechazó la clave de API: revisa GEMINI_API_KEY en .env."
    if exc.code == 404:
        return f"Gemini no encontró el modelo {model}: revisa GEMINI_MODEL en .env."
    return f"Gemini respondió con un error ({exc.code})."


# --- Conversión entre los tipos del agente y los de Gemini ------------------------------


def to_gemini_tool(tools: Sequence[ToolSpec]) -> gtypes.Tool:
    """Las herramientas MCP pasan como declaraciones de función con su esquema JSON."""
    return gtypes.Tool(
        function_declarations=[
            gtypes.FunctionDeclaration(
                name=tool.name,
                description=tool.description,
                parameters_json_schema=dict(tool.input_schema) or {"type": "object"},
            )
            for tool in tools
        ]
    )


def to_gemini_content(message: Message) -> gtypes.Content:
    match message:
        case UserMessage(text=text):
            return gtypes.Content(role="user", parts=[gtypes.Part(text=text)])
        case AssistantMessage(raw=gtypes.Content() as raw):
            # Se reenvía el contenido original: conserva las firmas de razonamiento.
            return raw
        case AssistantMessage(text=text, tool_calls=calls):
            parts = [gtypes.Part(text=text)] if text else []
            parts += [
                gtypes.Part(
                    function_call=gtypes.FunctionCall(
                        id=call.id, name=call.name, args=dict(call.arguments)
                    )
                )
                for call in calls
            ]
            return gtypes.Content(role="model", parts=parts)
        case ToolResultMessage(call=call, content=content, is_error=is_error):
            key = "error" if is_error else "result"
            return gtypes.Content(
                role="user",
                parts=[
                    gtypes.Part(
                        function_response=gtypes.FunctionResponse(
                            id=call.id, name=call.name, response={key: content}
                        )
                    )
                ],
            )
    raise TypeError(f"mensaje no soportado: {type(message).__name__}")


def from_gemini_response(response: gtypes.GenerateContentResponse) -> LLMResponse:
    """Extrae texto e invocaciones del primer candidato."""
    candidate = response.candidates[0] if response.candidates else None
    content = candidate.content if candidate else None
    if content is None or not content.parts:
        reason = candidate.finish_reason if candidate else "sin candidatos"
        raise LLMError(f"Gemini no devolvió contenido (motivo: {reason}).")

    texts = [part.text for part in content.parts if part.text and not part.thought]
    calls = tuple(
        ToolCall(
            name=part.function_call.name or "", arguments=_args(part), id=part.function_call.id
        )
        for part in content.parts
        if part.function_call is not None
    )
    return LLMResponse(text="".join(texts) or None, tool_calls=calls, raw=content)


def _args(part: gtypes.Part) -> dict[str, Any]:
    return dict(part.function_call.args or {}) if part.function_call else {}
