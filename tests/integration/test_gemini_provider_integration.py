"""Prueba de integración de GeminiProvider contra la API real de Gemini (#33).

Requiere ``GEMINI_API_KEY`` y ``GEMINI_MODEL`` en ``.env``; si faltan, se omite. Consume una
solicitud de la cuota. Se ejecuta con ``uv run pytest -m integration``; la CI la excluye.
"""

from pathlib import Path

import pytest

from agent.providers import LLMError, OutboundLog, ToolSpec, UserMessage
from agent.providers.gemini import GeminiProvider, load_gemini_settings

pytestmark = pytest.mark.integration

BUSCAR = ToolSpec(
    name="crm.buscar_clientes",
    description="Busca clientes en el CRM por nombre o razón social.",
    input_schema={
        "type": "object",
        "properties": {
            "texto": {"type": "string", "description": "Nombre o parte del nombre"},
            "justificacion": {"type": "string", "description": "Por qué invocas la herramienta"},
        },
        "required": ["texto"],
    },
)


@pytest.fixture
def provider(tmp_path: Path) -> GeminiProvider:
    try:
        settings = load_gemini_settings()
    except LLMError as exc:
        pytest.skip(str(exc))
    return GeminiProvider(settings, outbound_log=OutboundLog(tmp_path / "llm_outbound.jsonl"))


async def test_simple_query_returns_well_formed_tool_call(
    provider: GeminiProvider, tmp_path: Path
) -> None:
    """Criterio de #33: con Gemini, una consulta simple devuelve una invocación bien formada."""
    response = await provider.generate(
        [UserMessage("Busca en el CRM al cliente Comercial Rojas.")],
        [BUSCAR],
        system="Eres un asistente comercial. Usa las herramientas disponibles para responder.",
    )

    assert len(response.tool_calls) >= 1
    call = response.tool_calls[0]
    assert call.name == "crm.buscar_clientes"
    assert isinstance(call.arguments.get("texto"), str)
    assert "rojas" in call.arguments["texto"].lower()
    assert (tmp_path / "llm_outbound.jsonl").exists()
