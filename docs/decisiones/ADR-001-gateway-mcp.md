# ADR-001 · Gobernanza como gateway MCP agregador

- **Estado:** aceptada
- **Fecha:** 2026-12-13
- **Tarea:** #22 (historia #7 · HT02)

## Contexto

El agente debe operar sobre Odoo (CRM y Facturación) con tres garantías: denegación por
defecto, aprobación humana en riesgo alto y auditoría de toda decisión (invariantes 1, 2, 4 y 5
de `AGENTS.md`). Además, la empresa debe poder habilitar herramientas y cambiar políticas sin
programar.

Los agentes se conectan a sus herramientas con MCP (*Model Context Protocol*). La pregunta es
**dónde** se aplican los controles.

## Alternativas consideradas

| Alternativa | Ventaja | Problema |
|---|---|---|
| Controles **dentro de cada servidor MCP** | Sin componente adicional | Cada servidor repite la lógica; un servidor nuevo o mal hecho queda sin gobierno; la auditoría queda repartida |
| Controles **en el agente** | Simple para un solo agente | El agente es la parte no confiable: el modelo puede ser inducido por instrucciones maliciosas (OWASP LLM01) |
| **Gateway MCP agregador** (proxy) entre el agente y los servidores | Un solo punto de control y de auditoría; cualquier cliente MCP queda gobernado sin modificarlo | Agrega un componente y un salto de red local |

## Decisión

La gobernanza se implementa como un **gateway MCP agregador** (`src/gateway`):

1. El gateway es el **único** servidor MCP que conoce el agente. Publica en `/mcp` solo las
   herramientas habilitadas y con política, con un prefijo por servidor (`crm.buscar_clientes`,
   `facturacion.validar_factura`).
2. Cada invocación pasa por el mismo recorrido: política → riesgo → (aprobación) →
   desenmascarado → ejecución → enmascarado del resultado → auditoría.
3. Los servidores MCP (`src/mcp_servers`) **no contienen reglas de gobernanza**: solo traducen
   cada herramienta en operaciones sobre Odoo con `odoo_client`. El gateway los lanza como
   subprocesos.
4. Lo configurable vive en YAML (`config/`): servidores y herramientas, políticas y niveles de
   riesgo, datos sensibles y usuarios del panel.

### Contrato de transporte

| Tramo | Protocolo | Motivo |
|---|---|---|
| Agente → gateway | **MCP sobre Streamable HTTP** en `/mcp`, más `POST /api/mask` (HTTP + JSON) | Son procesos independientes; HTTP permite que el panel y la API compartan la misma aplicación FastAPI |
| Gateway → servidores MCP | **MCP sobre stdio** (subprocesos) | Los servidores no abren puertos: solo el gateway puede hablarles (refuerza el invariante 1) |
| Servidores MCP → Odoo | API JSON-2 con usuario técnico (ver [ADR-005](ADR-005-odoo-api.md)) | Mínimo privilegio también en Odoo |

El gateway escucha solo en `127.0.0.1`.

## Consecuencias

- **Positivas:**
  - Un solo lugar para aplicar y probar los controles.
  - Agregar un servidor MCP o un agente no requiere tocar la gobernanza.
  - La auditoría es completa porque toda decisión pasa por el mismo punto.
- **Negativas:**
  - El gateway es un punto único de falla: si se cae, el agente no puede operar. Es aceptable
    porque así **falla cerrado**.
  - Más complejidad que llamar a Odoo directamente, y un salto adicional por invocación.
- **Riesgos y mitigación:**
  - Que alguien configure el agente para hablar directo con un servidor MCP u Odoo: los
    servidores no exponen red (stdio) y el agente solo recibe la dirección del gateway
    (RS-GW-01).
  - Que un servidor de terceros se cuele por configuración: solo se aceptan servidores propios
    (invariante 7, RS-MCP-01), y `config/mcp_servers.yaml` se valida al iniciar (#28).
