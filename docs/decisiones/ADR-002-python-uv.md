# ADR-002 · Python 3.12, uv y SDK MCP oficial

- **Estado:** aceptada
- **Fecha:** 2026-12-13
- **Tarea:** #22 (historia #7 · HT02)

## Contexto

El equipo es de dos personas y el plazo es de siete semanas y media. Se necesita un lenguaje
con buen soporte para MCP, para el SDK de Gemini y para una aplicación web sencilla (panel),
y un entorno reproducible en ambos equipos y en la CI.

## Alternativas consideradas

| Alternativa | Comentario |
|---|---|
| **Python** | SDK MCP oficial (`mcp` 2.x, con `MCPServer`, antes `FastMCP`), SDK de Gemini (`google-genai`), FastAPI, pydantic; el equipo ya lo conoce |
| TypeScript / Node | SDK MCP oficial también disponible, pero el equipo tiene menos experiencia y el ecosistema de Odoo y de datos es más débil |
| pip + venv / Poetry (gestores) | Más lentos o con más pasos; sin un archivo de bloqueo tan simple de verificar en la CI |

## Decisión

1. **Python 3.12** (`requires-python = ">=3.12"`).
2. **uv** como gestor de dependencias y entornos: `uv sync`, `uv run`, y `uv.lock` versionado.
   La CI usa `uv sync --locked` y falla si el lock no coincide con `pyproject.toml`.
3. **Backend de build `uv_build`** con varios paquetes en `src/`, declarados explícitamente en
   `module-name` (`odoo_client`, `mcp_servers`, `gateway`, `panel`, `agent`, `common`). Un
   paquete nuevo se agrega a esa lista y a `tests/unit/test_packages.py`.
4. **Bibliotecas principales:** `mcp` (SDK oficial), FastAPI + Jinja2 + uvicorn (gateway y
   panel), pydantic y pydantic-settings (configuración y validación), httpx (Odoo),
   `google-genai` (Gemini), `cryptography` (Fernet), PyYAML.
5. **Calidad:** `ruff` (lint y formato, reglas `E,W,F,I,B,UP,S`, 100 columnas) y `pytest` con
   pruebas en `tests/unit`, `tests/integration` (marca `integration`) y `tests/security`.

## Consecuencias

- **Positivas:**
  - Un solo lenguaje para todos los componentes.
  - Instalación idéntica en cada equipo con `uv sync`.
  - Las reglas `S` de ruff (bandit) detectan patrones inseguros en cada PR.
- **Negativas:**
  - Cada paquete nuevo de `src/` hay que registrarlo a mano en `module-name`.
- **Diferencia con el informe:** el informe indica que las pruebas de integración corren en
  GitHub Actions en cada PR. En la CI actual **solo corren las unitarias**
  (`pytest -m "not integration"`), porque no hay un Odoo disponible en GitHub Actions. Las de
  integración se ejecutan localmente con Odoo en Docker y su resultado se informa en el PR.
  Levantar Odoo como servicio en la CI queda como mejora posible si el tiempo lo permite.
