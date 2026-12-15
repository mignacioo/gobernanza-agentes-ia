# Arquitectura del prototipo

Resume la arquitectura descrita con el modelo de vistas 4+1 en el informe del proyecto
(Sumativa 02) y la ajusta a lo implementado. Las decisiones se registran como ADR en
[`docs/decisiones/`](decisiones/) y las amenazas con sus mitigaciones en el
[modelo STRIDE](amenazas.md).

## Partes interesadas y vistas

| Parte interesada | Preocupación principal | Dónde se responde |
|---|---|---|
| Ejecutivo comercial | ¿Qué puede pedirle al agente y qué ocurre con sus solicitudes? | Casos de uso, flujo de una acción |
| Supervisor y auditor | ¿Cómo se controla y se demuestra lo que hizo el agente? | Flujo de una acción, datos persistentes |
| Equipo de desarrollo | ¿Qué módulos componen el sistema y cómo se comunican? | Componentes, contrato de transporte |
| Responsable de protección de datos | ¿Dónde viajan y se guardan los datos personales? | Flujo de una acción, [ADR-003](decisiones/ADR-003-gemini-provider.md) |
| Administrador de la plataforma | ¿Qué se configura y dónde se ejecuta cada componente? | Configuración, vista física |

## Casos de uso principales

| Actor | Casos de uso |
|---|---|
| Ejecutivo comercial (vía agente) | Consultar información comercial, registrar avance, preparar borrador de factura, solicitar emisión de factura |
| Supervisor (panel) | Aprobar o rechazar acciones de riesgo alto |
| Auditor (panel) | Consultar la traza y verificar la integridad del registro |
| Administrador | Configurar conectores MCP, políticas y usuarios del panel |
| Responsable de protección de datos | Definir qué datos son sensibles |

Escenario principal (**solicitar emisión de factura**): el ejecutivo pide emitir una factura en
borrador; el modelo propone `facturacion.validar_factura`; el gateway la clasifica como riesgo
alto y crea una solicitud; el supervisor la aprueba en el panel; el gateway revalida la factura
en Odoo, la ejecuta y registra la aprobación y el resultado. Si no hay política, la acción se
bloquea; si el supervisor rechaza, la factura queda en borrador; si una instrucción maliciosa en
los datos induce otra herramienta, el gateway la bloquea.

## Componentes

```
 Ejecutivo comercial                    Supervisor / Auditor
        │                                        │
        ▼                                        ▼ HTTP (sesión)
 ┌──────────────┐  MCP (HTTP)   ┌───────────────────────────────────────┐
 │ Agente CLI   │──────────────▶│ Gateway de gobernanza (FastAPI)       │
 │ LLMProvider  │◀──────────────│  /mcp    servidor MCP agregador       │
 └──┬───────┬───┘               │  /panel  panel web                    │
    │       │ /api/mask         │  /api    enmascaramiento, estado      │
    │       └──────────────────▶│                                       │
    │ HTTPS                     │  policy · approvals · masking · vault │
    ▼                           │  audit (SQLite, hash encadenado)      │
 ┌──────────┐                   └──────────────┬────────────────────────┘
 │ Gemini   │                                  │ MCP (stdio, subprocesos)
 └──────────┘                 ┌────────────────┴───────────────┐
                              ▼                                ▼
                     ┌─────────────────┐             ┌──────────────────┐
                     │ MCP server CRM  │             │ MCP server       │
                     │                 │             │ Facturación      │
                     └────────┬────────┘             └────────┬─────────┘
                              └───────────┬───────────────────┘
                                          ▼ odoo_client · API JSON-2 (agente_api)
                                 ┌──────────────────┐
                                 │ Odoo Community 20│
                                 │ (Docker + PG 17) │
                                 └──────────────────┘
```

| Componente | Paquete | Responsabilidad | Tecnología |
|---|---|---|---|
| Agente | `src/agent` | Bucle de conversación, cliente MCP del gateway y proveedor del modelo | SDK MCP, `google-genai` |
| Gateway: servidor MCP agregador | `src/gateway` | Publica en `/mcp` las herramientas habilitadas y aplica los controles | FastAPI, `MCPServer` del SDK `mcp` |
| Gateway: políticas y aprobaciones | `src/gateway` | Evalúa políticas y riesgo; cola de solicitudes | pydantic, SQLite |
| Gateway: enmascaramiento y bóveda | `src/gateway` | Detecta datos sensibles; tokens y valores cifrados | HMAC-SHA256, Fernet |
| Gateway: auditoría | `src/gateway` | Registro encadenado de solo inserción | SHA-256, SQLite |
| Panel | `src/panel` | Aprobación, traza y verificación de integridad | FastAPI, Jinja2 |
| Servidores MCP | `src/mcp_servers` | Herramientas de CRM y Facturación; sin reglas de gobernanza | `MCPServer` (stdio), `mcp_servers.common.build_server` |
| Cliente de Odoo | `src/odoo_client` | Encapsula la API JSON-2 con errores tipados | httpx, pydantic-settings |
| Utilidades | `src/common` | Código compartido (RUT, carga de configuración) | — |

## Contrato de transporte

| Interfaz | Protocolo | Entre |
|---|---|---|
| `/mcp` | MCP sobre **Streamable HTTP** | Agente → gateway |
| `/api/mask` | HTTP con JSON | Agente → gateway |
| `/panel` | HTTP con sesión autenticada (y token CSRF en las acciones) | Supervisor y auditor → gateway |
| MCP stdio | MCP sobre entrada y salida estándar | Gateway → servidores MCP (subprocesos) |
| API externa de Odoo | **JSON-2** con API key de `agente_api` ([ADR-005](decisiones/ADR-005-odoo-api.md)) | `odoo_client` → Odoo |
| API de Gemini | HTTPS | `GeminiProvider` → Gemini |

Los servidores MCP no abren puertos: solo el gateway, que escucha en `127.0.0.1`, puede
hablarles ([ADR-001](decisiones/ADR-001-gateway-mcp.md)).

## Flujo de una acción

1. El ejecutivo escribe en el agente. El agente **enmascara** su mensaje vía `POST /api/mask`
   antes de enviarlo a Gemini.
2. Gemini propone invocar una herramienta (por ejemplo, `facturacion.validar_factura`) con
   argumentos que pueden contener *tokens* (`<RUT_7f3a>`).
3. El agente envía la invocación al **gateway** por MCP.
4. El gateway:
   1. **Evalúa la política** (agente + herramienta + argumentos). Sin política ⇒ bloqueo.
   2. **Clasifica el riesgo**: bajo ⇒ ejecuta; medio ⇒ ejecuta y marca para revisión;
      alto ⇒ crea una **solicitud de aprobación** y responde al agente con su identificador.
   3. **Desenmascara** los argumentos (bóveda local) y ejecuta en el servidor MCP
      correspondiente.
   4. **Enmascara** el resultado antes de devolverlo al agente.
   5. **Registra** la decisión y el resultado en el **registro de auditoría** encadenado con
      hash.
5. El supervisor aprueba o rechaza en el panel. Al aprobar, el gateway **vuelve a leer** el
   registro en Odoo (por ejemplo, que la factura siga en borrador y con el mismo monto), ejecuta
   la acción y la registra. Si el registro cambió, la solicitud no se ejecuta.

La aprobación es **asíncrona**: el agente no espera; la solicitud queda guardada y sobrevive a
reinicios.

## Vista física

Todo corre en un único equipo:

| Elemento | Dónde se ejecuta |
|---|---|
| Agente | Proceso Python en la terminal del ejecutivo |
| Gateway y panel | Proceso Python de larga duración (uvicorn), en `127.0.0.1` |
| Servidores MCP | Subprocesos del gateway |
| Odoo y PostgreSQL | Contenedores Docker (`docker compose up -d`) |
| Base del gateway | Archivo `data/gateway.db` |

La única comunicación externa es la llamada HTTPS al modelo de lenguaje.

## Datos persistentes

Los datos viven en tres lugares, cada uno según su naturaleza ([ADR-004](decisiones/ADR-004-sqlite.md)):

- **SQLite del gateway** (`data/gateway.db`): estado que cambia con cada acción.
- **YAML en `config/`**: configuración definida por personas, versionada en git.
- **PostgreSQL de Odoo**: datos de negocio. El gateway no los copia; guarda solo referencias
  (`account.move 57`) y consulta Odoo cuando los necesita.

| Tabla | Contenido |
|---|---|
| `approvals` | Solicitudes de aprobación y su estado (PENDIENTE, APROBADA, RECHAZADA, EJECUTADA) |
| `audit_log` | Registro de solo inserción, cada fila con `prev_hash` y `hash` (SHA-256) |
| `vault` | Token ↔ valor real cifrado (Fernet, clave en `.env`) |

## Configuración (`config/`)

| Archivo | Uso |
|---|---|
| `mcp_servers.yaml` | Qué servidores levanta el gateway y qué herramientas expone cada uno (#28) |
| `policies.yaml` | Política activa: agentes, herramientas permitidas, nivel de riesgo, condiciones |
| `policies/base/*.yaml` | Plantillas base que la empresa selecciona y ajusta |
| `masking.yaml` | Campos y patrones considerados sensibles |
| `users.yaml` | Usuarios del panel con contraseña cifrada y rol |

Todos los archivos se validan con pydantic (RS-VAL-01). Si uno es inválido al iniciar, el
gateway informa un error claro y no arranca. No hay recarga en caliente: un cambio se aplica
reiniciando el gateway.

## Decisiones (ADR)

| ADR | Decisión |
|---|---|
| [ADR-001](decisiones/ADR-001-gateway-mcp.md) | Gobernanza como gateway MCP agregador; contrato de transporte |
| [ADR-002](decisiones/ADR-002-python-uv.md) | Python 3.12, uv, SDK MCP oficial y herramientas de calidad |
| [ADR-003](decisiones/ADR-003-gemini-provider.md) | Gemini detrás de `LLMProvider`; enmascaramiento con HMAC y bóveda Fernet |
| [ADR-004](decisiones/ADR-004-sqlite.md) | SQLite para aprobaciones, auditoría y bóveda |
| [ADR-005](decisiones/ADR-005-odoo-api.md) | API JSON-2 de Odoo con usuario técnico de mínimo privilegio |

## Diferencias con el informe y pendientes

El informe de la Sumativa 02 se escribió antes de implementar. El informe final (#59) ya
incorpora estas diferencias; la tabla queda como registro de lo que cambió y de lo pendiente.

| Tema | Sumativa 02 | Repositorio | Estado |
|---|---|---|---|
| API de Odoo | "RPC" | JSON-2 (XML-RPC y JSON-RPC obsoletas desde Odoo 19) | ADR-005; corregido en el informe final |
| Usuario técnico sin eliminación | Grupos estándar | Accesos de *Facturando* personalizados sin *Eliminar* | ADR-005; corregido en el informe final |
| Pruebas de integración en CI | Corren en cada PR | La CI corre unitarias y de seguridad en cada PR y en cada push a `dev` y `main` (#98); las de integración, localmente | ADR-002; corregido en el informe final |
| Escaneo de secretos en CI | Incluido | No existe ni tiene issue | Trabajo futuro |
| Hash de contraseñas del panel | Argon2id | `bcrypt` (costo 12) | #50; corregido en el informe final |
| Expiración de la sesión del panel | 15 minutos | 30 minutos de inactividad (`PANEL_SESSION_MINUTES`) | #50; corregido en el informe final |
| Clave HMAC de los tokens | Variable propia en `.env` | Se deriva de `VAULT_KEY` con HKDF: una sola clave en `.env` | #45; corregido en el informe final |
| Identidad del ejecutivo y del agente | Token por ejecutivo y clave por agente | Solo la cabecera `X-Agent-Id`, con el gateway en `127.0.0.1` | Trabajo futuro |
| Esquema de datos | Columnas en español, estados en mayúsculas, `solicitado_por` | Columnas en inglés, estados en minúsculas, `expirada` y `fallida`, sin `solicitado_por` | Corregido en el informe final (Tablas 36–38 y Anexo C) |
| Recarga de la configuración | En caliente | Se valida al iniciar; un archivo inválido impide el arranque | Corregido en el informe final |
| Estado de avance | Al 25-nov | Las 14 historias implementadas al 14-dic | Corregido en el informe final |
