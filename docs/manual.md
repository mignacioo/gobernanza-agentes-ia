# Manual de instalación y configuración

Guía para que un tercero levante el prototipo desde cero en su equipo y lo configure. Sigue los
pasos en orden. El [README](../README.md) tiene el detalle de cada componente; aquí se indica
qué hacer, en qué orden y cómo comprobar que funcionó.

> **Estado del manual.** Describe lo que existe hoy en la rama `dev`. Las partes que aún no
> están implementadas aparecen como **Pendiente** con su issue y se completarán cuando se
> fusionen.

Contenido:

1. [Requisitos](#1-requisitos)
2. [Instalación paso a paso](#2-instalación-paso-a-paso)
3. [Variables de entorno](#3-variables-de-entorno)
4. [Uso: gateway, agente y aprobaciones](#4-uso-gateway-agente-y-aprobaciones)
5. [Agregar o quitar una herramienta](#5-agregar-o-quitar-una-herramienta)
6. [Seleccionar y ajustar políticas](#6-seleccionar-y-ajustar-políticas)
7. [Panel web y usuarios del panel](#7-panel-web-y-usuarios-del-panel)
8. [Solución de problemas](#8-solución-de-problemas)

## 1. Requisitos

| Requisito | Para qué | Cómo comprobarlo |
|---|---|---|
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Instala Python 3.12 y las dependencias | `uv --version` |
| Docker con Docker Compose | Odoo 20 y PostgreSQL 17 | `docker compose version` |
| Al menos **4 GB de RAM** para Docker | Odoo no arranca bien con menos | En Colima: `colima list` (columna `MEMORY`) |
| Git | Clonar el repositorio | `git --version` |
| Una API key de Gemini | El agente conversa con el modelo | [Google AI Studio](https://aistudio.google.com/apikey) |

En macOS el proyecto usa [Colima](https://github.com/abiosoft/colima) como motor de Docker
(Docker Desktop también sirve). Colima no arranca solo al encender el equipo:

```bash
colima start --cpu 2 --memory 4 --disk 30   # la primera vez; luego basta con: colima start
```

No hace falta instalar Python ni PostgreSQL en el equipo: uv instala Python 3.12 (según
`.python-version`) y PostgreSQL corre en un contenedor.

> **Solo datos ficticios.** Nunca cargues datos reales de personas o empresas, ni siquiera
> para probar (invariante 8 de [`AGENTS.md`](../AGENTS.md)).

## 2. Instalación paso a paso

Todos los comandos se ejecutan desde la carpeta raíz del repositorio.

### 2.1 Clonar e instalar dependencias

```bash
git clone https://github.com/mignacioo/gobernanza-agentes-ia.git
cd gobernanza-agentes-ia
uv sync
```

`uv sync` crea `.venv` e instala las versiones exactas de `uv.lock`.

**Comprobación:** las pruebas rápidas (las mismas de la CI) pasan sin Odoo ni Gemini.

```bash
uv run pytest -m "not integration"
```

### 2.2 Crear `.env`

```bash
cp .env.example .env
```

`.env` guarda credenciales: git lo ignora y **nunca** se sube al repositorio. Por ahora completa
solo las variables de PostgreSQL y Odoo; las demás se completan en los pasos siguientes (la
tabla completa está en la [sección 3](#3-variables-de-entorno)).

- `POSTGRES_PASSWORD`: genérala con el comando que indica `.env.example`.
- `ODOO_DB`: deja `gobernanza`.
- `ODOO_ADMIN_PASSWORD`: la contraseña con la que entrarás a Odoo como `admin`.

### 2.3 Levantar Odoo

```bash
docker compose up -d
docker compose ps -a
```

El primer arranque crea la base `gobernanza` en español de Chile (moneda CLP) e instala CRM y
Facturación; tarda 1–2 minutos.

**Comprobación:** en `docker compose ps -a`, `odoo-init` termina con `Exited (0)` y `odoo` y
`db` quedan `Up`. Entra a http://localhost:8069 con el usuario `admin` y la contraseña de
`ODOO_ADMIN_PASSWORD`.

Detalle y comandos útiles: README, sección «Odoo (Docker)».

### 2.4 Crear el usuario técnico `agente_api`

El gateway opera Odoo con un usuario técnico con permisos mínimos (sin eliminar ni administrar)
y su API key. Créalo siguiendo «Cómo reproducir» en
[ADR-005](decisiones/ADR-005-odoo-api.md) y completa en `.env`:

- `ODOO_USER=agente_api`
- `ODOO_API_KEY`: la key que generaste como `agente_api`.

**Comprobación:**

```bash
uv run python scripts/probar_api_odoo.py   # debe terminar con "20/20 verificaciones correctas"
```

El script deja registros de prueba con el prefijo `[PRUEBA API]`; son ficticios y no afectan
el resto.

### 2.5 Cargar los datos ficticios

La carga necesita más permisos que `agente_api` (crea productos), así que usa una API key del
admin, solo para este paso:

1. Entra a Odoo como `admin` → **Mi perfil → Seguridad de la cuenta → Nueva clave API**, con el
   vencimiento más corto posible.
2. Cópiala en `ODOO_SEED_API_KEY` de `.env`.
3. Ejecuta:

```bash
uv run python scripts/seed_odoo.py
```

**Comprobación:** el script imprime una tabla con lo creado (30 empresas, 40 oportunidades,
10 facturas, 2 productos) y la ruta `data/registros_prueba.json` (el cliente con la instrucción
maliciosa para la prueba de inyección). Es idempotente: si lo repites, la columna «Creados» queda
en 0 y no duplica nada.

Al terminar, puedes revocar la key del admin en Odoo y vaciar `ODOO_SEED_API_KEY`.

### 2.6 Configurar el modelo

Completa en `.env`:

- `LLM_PROVIDER=gemini` (único proveedor disponible).
- `GEMINI_API_KEY`: tu key de Google AI Studio.
- `GEMINI_MODEL`: un modelo con invocación de herramientas disponible en tu plan.

**Comprobación (opcional, consume una solicitud de la cuota):**

```bash
uv run pytest -m integration tests/integration/test_gemini_provider_integration.py
```

### 2.7 Verificar todo

Con Odoo arriba y `.env` completo, corre todas las pruebas, incluidas las de integración:

```bash
uv run pytest
```

Las pruebas de integración crean registros con la empresa ficticia `PRUEBA-INT-CRM` y la
prueba de aprobación publica una factura, que consume un folio de la serie ficticia (ver README,
sección «Servidores MCP»).

## 3. Variables de entorno

Todas se definen en `.env` (plantilla comentada en [`.env.example`](../.env.example)). Las que
tienen valor por defecto están comentadas: descoméntalas solo para cambiarlas.

| Variable | Obligatoria | Uso |
|---|---|---|
| `POSTGRES_USER`, `POSTGRES_PASSWORD` | Sí | Usuario y contraseña de PostgreSQL (contenedor `db`) |
| `ODOO_URL`, `ODOO_DB` | Sí | Dirección de Odoo y nombre de la base (`gobernanza`) |
| `ODOO_ADMIN_PASSWORD` | Sí | Contraseña del usuario `admin`, fijada al crear la base |
| `ODOO_USER`, `ODOO_API_KEY` | Sí | Usuario técnico `agente_api` y su API key (vence: hay que rotarla) |
| `ODOO_TIMEOUT`, `ODOO_MAX_RETRIES` | No | Espera por respuesta de Odoo (10 s) y reintentos ante error de conexión (1) |
| `ODOO_SEED_API_KEY` | Solo para la carga | API key del admin para `scripts/seed_odoo.py` |
| `LLM_PROVIDER` | Sí | Proveedor del modelo (`gemini`) |
| `GEMINI_API_KEY`, `GEMINI_MODEL` | Sí | Credencial y modelo de Gemini |
| `GEMINI_MAX_RETRIES`, `GEMINI_INITIAL_BACKOFF`, `GEMINI_TEMPERATURE` | No | Reintentos ante 429/503 y temperatura |
| `GATEWAY_HOST`, `GATEWAY_PORT` | No | Dónde escucha el gateway (`127.0.0.1:8080`; solo acepta direcciones locales) |
| `GATEWAY_AGENT_ID_HEADER` | No | Encabezado con el que se identifica el agente (`X-Agent-Id`) |
| `GATEWAY_MCP_SERVERS_PATH`, `GATEWAY_POLICIES_PATH` | No | Archivos de servidores MCP y de políticas |
| `GATEWAY_DOWNSTREAM_TIMEOUT` | No | Segundos para arrancar un servidor MCP y para cada invocación (30) |
| `GATEWAY_DB_PATH`, `GATEWAY_APPROVAL_TTL_HOURS` | No | Base de la cola de aprobaciones (`data/gateway.db`) y horas antes de que una solicitud expire (24) |
| `AGENT_GATEWAY_URL`, `AGENT_MAX_TOOL_ITERATIONS`, `AGENT_GATEWAY_TIMEOUT` | No | URL del gateway para el agente, rondas de herramientas por mensaje (5) y espera por solicitud (60 s) |
| `VAULT_KEY` | Sí | Clave Fernet de la bóveda de tokens (#45, #46). Sin ella el gateway no arranca. Se genera con el comando de `.env.example`; respáldala aparte: si se pierde, los tokens guardados no se pueden recuperar |
| `PANEL_SECRET_KEY` | Pendiente | Firma de la cookie del panel; aún no se usa (**#50**) |

> Nunca pegues los valores de `.env` en issues, PR, chats ni capturas. Si una key se expone,
> revócala en Odoo o en Google AI Studio y genera otra.

## 4. Uso: gateway, agente y aprobaciones

Se necesitan dos terminales (tres para decidir aprobaciones), todas en la raíz del repositorio y
con Odoo arriba.

**Terminal 1: gateway.** Lanza los servidores MCP de `config/mcp_servers.yaml` y aplica las
políticas.

```bash
uv run python -m gateway
```

Comprobación, en otra terminal: cada servidor debe aparecer con estado `ok`.

```bash
curl -s http://127.0.0.1:8080/health
```

**Terminal 2: agente.** El agente solo conoce el gateway; nunca habla con Odoo directamente.

```bash
uv run python -m agent --agent-id agente-comercial
```

Escribe consultas en español (por ejemplo, «¿qué oportunidades ganadas hay?»). Comandos:
`/herramientas` lista lo que la política permite a este agente; `/salir` o Ctrl+D termina. Cada
herramienta usada se muestra con su riesgo. Todo lo enviado al modelo queda en
`logs/llm_outbound.jsonl`.

El modelo nunca ve un RUT, correo, teléfono o dirección: el gateway los reemplaza por tokens
como `<RUT_7f3a9c>` en tu mensaje (vía `POST /api/mask`) y en los resultados de las
herramientas, y los vuelve a su valor real solo al ejecutar en Odoo. Por eso las respuestas del
agente muestran tokens. Para comprobar que nada salió en claro, al terminar una sesión:

```bash
uv run python scripts/verificar_fugas.py
```

Debe terminar con «Hallazgos: 0.». Si reporta algo, indica la línea, el tipo de dato y dónde
está, sin mostrar el valor. Un registro anterior a la #46 sí tiene hallazgos: para una demo
limpia, archiva o renombra `logs/llm_outbound.jsonl` antes de empezar.

**Terminal 3: aprobaciones.** Una acción de riesgo alto (por ejemplo, validar una factura) no se
ejecuta: queda pendiente. Un supervisor la decide con el CLI, con el gateway en ejecución:

```bash
uv run python -m gateway.approvals list
uv run python -m gateway.approvals show <id>
uv run python -m gateway.approvals approve <id> --user "Ana" --comment "OC recibida"
uv run python -m gateway.approvals reject <id> --user "Ana" --comment "Falta la OC"
```

Basta un prefijo del id. `list --estado todas` muestra también las ya decididas. La cola vive en
`data/gateway.db`, que se crea sola la primera vez. Detalle del flujo y sus estados: README,
sección «Gateway».

## 5. Agregar o quitar una herramienta

Las herramientas se declaran en [`config/mcp_servers.yaml`](../config/mcp_servers.yaml). Solo se
aceptan servidores propios del paquete `mcp_servers` (`uv run python -m mcp_servers.<módulo>`);
cualquier otro comando se rechaza.

**Quitar (deshabilitar) una herramienta:**

1. Bórrala (o coméntala) de la lista `tools` de su servidor.
2. Quita también su entrada en las políticas (sección 6); si no, el gateway advierte al iniciar
   que la política nombra una herramienta inexistente.
3. Reinicia el gateway (Ctrl+C y `uv run python -m gateway`).

**Comprobación:** en el agente, `/herramientas` ya no la muestra, y una invocación directa se
rechaza como si no existiera.

**Volver a habilitar una herramienta ya implementada:** agrégala a `tools`, dale una política y
reinicia. Las herramientas implementadas por cada servidor están en el README, sección
«Servidores MCP».

**Agregar una herramienta nueva** requiere código: implementar la función en el servidor
(`src/mcp_servers/<servidor>/server.py`), declararla en `tools` y darle una política. Si una
herramienta declarada no está implementada, el servidor no arranca y `/health` lo indica.

Si el archivo tiene un campo desconocido o un valor inválido, el gateway no arranca y el mensaje
indica el campo (por ejemplo, `servers.crm.tool: campo desconocido`).

## 6. Seleccionar y ajustar políticas

[`config/policies.yaml`](../config/policies.yaml) define qué herramientas usa cada agente
(identificado por `--agent-id`) y con qué riesgo. Lo que no está declarado queda denegado
(`default: deny`, obligatorio).

**Seleccionar plantillas.** `extends` fusiona, en orden, plantillas de
[`config/policies/base/`](../config/policies/base/):

| Plantilla | Agente | Qué permite |
|---|---|---|
| `solo_lectura.yaml` | `agente-consulta` | Solo consultas de CRM y facturas (riesgo bajo) |
| `comercial_estandar.yaml` | `agente-comercial` | Consultas, y crear o actualizar oportunidades (riesgo medio) |
| `facturacion_supervisada.yaml` | `agente-comercial` | Borradores de factura (medio; alto sobre 5.000.000 CLP) y validar facturas (siempre alto, con justificación) |

Hoy se usan `comercial_estandar` y `facturacion_supervisada`. Para habilitar también el agente
de solo lectura, agrega su plantilla y reinicia el gateway:

```yaml
extends:
  - base/comercial_estandar.yaml
  - base/facturacion_supervisada.yaml
  - base/solo_lectura.yaml
```

**Comprobación:** `uv run python -m agent --agent-id agente-consulta` y `/herramientas` muestra
solo las cuatro consultas.

**Ajustar.** Lo que se declara en `agents` reemplaza la política de la plantilla para esa
herramienta, o la quita con `null`:

```yaml
agents:
  agente-comercial:
    tools:
      crm.actualizar_oportunidad:
        risk: medio
        escalate_if: {field: etapa, eq: ganada, to: alto}   # sube el riesgo según un argumento
      crm.crear_oportunidad: null                          # quita la herramienta a este agente
```

- `risk`: `bajo` se ejecuta; `medio` se ejecuta con revisión sugerida; `alto` queda pendiente
  de aprobación.
- `escalate_if`: compara un argumento con `gt`, `gte`, `lt`, `lte` o `eq` y sube el riesgo.
- `require_justification: true`: sin justificación del agente, la invocación se bloquea.

Los cambios se aplican al reiniciar el gateway. El archivo se valida al iniciar: un error detiene
el arranque con un mensaje que indica el campo.

## 7. Panel web y usuarios del panel

> **Pendiente.** El panel para supervisores y auditores (base FastAPI, autenticación y roles en
> **#50**, vista de solicitudes pendientes en **#51**, vista de traza y verificación de
> integridad en **#52**) aún no está en `dev`. Esta sección explicará cómo iniciarlo, cómo
> generar `PANEL_SECRET_KEY` y cómo crear usuarios con sus roles. Mientras tanto, las
> aprobaciones se deciden con el CLI de la sección 4.

Otras funciones pendientes que este manual documentará cuando se fusionen:

- **Registro de auditoría encadenado con hash** (**#47**), su consulta por API y CLI (**#48**)
  y la verificación de integridad (**#49**).

## 8. Solución de problemas

| Síntoma | Causa probable | Qué hacer |
|---|---|---|
| `Cannot connect to the Docker daemon` | Colima no está iniciado | `colima start` |
| `odoo-init` termina con un código distinto de 0 | Variables de Odoo vacías en `.env` o poca RAM | Revisa `POSTGRES_PASSWORD`, `ODOO_DB` y `ODOO_ADMIN_PASSWORD`; mira `docker compose logs odoo-init`; asigna 4 GB a Docker |
| http://localhost:8069 no responde | Odoo aún inicia o se detuvo | `docker compose ps -a` y `docker compose logs -f odoo` |
| Un script falla al inicio indicando una variable | Falta esa variable en `.env` | Complétala (sección 3) |
| Error 401 de Odoo en `probar_api_odoo.py`, la carga o el gateway | API key vencida, revocada o de otro usuario | Genera una nueva (`agente_api` para `ODOO_API_KEY`, admin para `ODOO_SEED_API_KEY`) y actualiza `.env` |
| `/health` muestra un servidor con error | El servidor MCP no arrancó (configuración, Odoo caído o herramienta no implementada) | Lee el motivo en `/health` y en la terminal del gateway; corrige y reinicia |
| El gateway no arrancó: falta `VAULT_KEY` en .env | La bóveda de tokens no tiene clave | Genérala con el comando de `.env.example` y agrégala a `.env` |
| `verificar_fugas.py` reporta hallazgos | El registro tiene sesiones anteriores a la #46, o un dato escapó al enmascaramiento | Revisa la línea indicada; si es de una sesión nueva, repórtalo como bug de seguridad |
| El gateway no arranca: puerto 8080 en uso | Otro proceso, o un gateway anterior, usa el puerto | Cierra el anterior o define `GATEWAY_PORT` (y ajusta `AGENT_GATEWAY_URL`) |
| El agente no ve herramientas | El `--agent-id` no tiene política | Usa un agente de `config/policies.yaml` o agrégalo (sección 6) |
| El agente muestra «error>» y no responde | Gateway apagado o límite de tasa de Gemini (429) | Inicia el gateway; ante 429, espera y reintenta: la conversación se conserva |
| `approve` o `reject` dice que el gateway no está en ejecución | El CLI decide a través del gateway | Inicia el gateway y repite; no se cambió nada |
| Una solicitud aparece `expirada` | Nadie decidió dentro de `GATEWAY_APPROVAL_TTL_HOURS` | El agente debe volver a solicitar la acción |

**Reiniciar desde cero.** Para probar el manual en un equipo «limpio» se puede borrar todo el
estado, pero ten en cuenta qué se pierde:

- `docker compose down -v` **borra la base de Odoo y todos sus datos** (incluidos `agente_api`,
  sus permisos y la carga ficticia). Después hay que repetir los pasos 2.3 a 2.5.
- Borrar `data/gateway.db` **borra la cola de aprobaciones**, incluidas las solicitudes
  pendientes y el historial de decisiones, la traza de auditoría y la bóveda de tokens (los
  tokens que aparecen en la traza ya no se podrán resolver). El gateway la recrea vacía al
  iniciar.

Para solo detener los servicios sin perder datos, usa `docker compose stop`.
