# ADR-003 · Gemini detrás de `LLMProvider` y enmascaramiento de datos sensibles

- **Estado:** aceptada
- **Fecha:** 2026-12-13
- **Tarea:** #22 (historia #7 · HT02)

## Contexto

El agente necesita un modelo de lenguaje con invocación de herramientas (*function calling*).
El proyecto no tiene presupuesto, así que se usa un plan gratuito. Al mismo tiempo, ningún dato
sensible en claro debe salir del entorno local (invariante 3) y el proyecto no debe quedar atado
a un proveedor.

**Condición del plan gratuito de Gemini:** Google puede usar el contenido de las solicitudes
para mejorar sus productos. Por eso, aunque los datos del prototipo son ficticios, se trata todo
lo que se envía al modelo como si fuera a terceros.

## Alternativas consideradas

| Alternativa | Comentario |
|---|---|
| **Gemini (API, plan gratuito)** | Invocación de herramientas, SDK oficial en Python, sin costo; el contenido puede usarse para entrenamiento |
| Modelos de pago (otros proveedores) | Mejores condiciones de datos, pero con costo |
| Modelo local (Ollama u otro) | Los datos no salen del equipo, pero exige hardware y la invocación de herramientas es menos confiable en modelos pequeños |

## Decisión

1. **Interfaz `LLMProvider`** en `src/agent`: el agente solo conoce esta interfaz.
   **`GeminiProvider`** es la implementación inicial (`google-genai`, `GEMINI_MODEL` en `.env`).
   Cambiar de proveedor significa escribir otra implementación, sin modificar el agente.
2. **Enmascaramiento antes del modelo.** RUT, correo, teléfono y dirección se reemplazan por
   tokens antes de llegar a Gemini:
   - El agente enmascara el mensaje del usuario con `POST /api/mask`; el gateway enmascara los
     resultados de las herramientas antes de devolverlos.
   - **Tokens determinísticos con HMAC-SHA256** y clave secreta (`<RUT_7f3a>`): el mismo dato
     da siempre el mismo token y no se puede deducir el valor.
   - **Bóveda local** (tabla `vault`, ver [ADR-004](ADR-004-sqlite.md)) con el valor real
     cifrado con **Fernet** (`VAULT_KEY` en `.env`). El gateway desenmascara los argumentos
     solo para ejecutar en Odoo.
   - Los campos y patrones sensibles se definen en `config/masking.yaml`.
3. **Registro de salida:** todo lo enviado al modelo se guarda en `logs/llm_outbound.jsonl`
   para poder auditar que no salió nada en claro (RS-DAT-01, RS-DAT-02).
4. Solo se usan **datos ficticios** (invariante 8).

## Consecuencias

- **Positivas:**
  - Sin costo de modelo; el agente no depende de Gemini.
  - Aunque el proveedor use el contenido, no recibe datos personales en claro.
- **Negativas:**
  - El modelo razona sobre tokens y no sobre los valores reales (por ejemplo, no puede validar un
    RUT); las herramientas deben aceptar tokens como argumentos.
  - Límites de uso del plan gratuito.
- **Clave del HMAC:** se deriva de `VAULT_KEY` con HKDF (#45), así `.env` guarda una sola clave
  y la de cifrado no se reutiliza en el HMAC.
- **Riesgo:** las instrucciones maliciosas dentro de los datos (OWASP LLM01) pueden llegar al
  modelo. Este ADR no las evita; las contiene el gateway (denegación por defecto y aprobación en
  riesgo alto, [ADR-001](ADR-001-gateway-mcp.md)) y se prueban con el registro trampa de #26.
