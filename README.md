# Gobernanza de agentes de IA (prototipo)

Prototipo académico que permite a un agente de IA operar sobre Odoo Community (CRM y Facturación) de forma **controlada, auditable y sin exponer datos sensibles**: conectores MCP configurables, políticas con denegación por defecto, aprobación humana en acciones de riesgo alto, enmascaramiento de datos y registro de auditoría encadenado con hash.

- Contexto para colaboradores y agentes de IA: [`AGENTS.md`](AGENTS.md)
- Arquitectura: [`docs/arquitectura.md`](docs/arquitectura.md)
- Requisitos de seguridad: [`docs/seguridad.md`](docs/seguridad.md)
- Backlog (fuente de verdad de los issues): [`backlog/backlog.yaml`](backlog/backlog.yaml)
- Tablero, sprints y avance: [GitHub Project](https://github.com/users/mignacio0803-hue/projects/1)

## Cargar el backlog en GitHub (una sola vez)

Requisitos: [GitHub CLI](https://cli.github.com/) autenticada (`gh auth login`) con permisos sobre este repositorio, y Python 3 con PyYAML.

```bash
pip install pyyaml
python scripts/crear_backlog.py --repo <usuario>/<repositorio> --dry-run   # revisar
python scripts/crear_backlog.py --repo <usuario>/<repositorio>             # crear
```

El script crea etiquetas, los milestones de cada sprint y 60 issues (6 épicas, 14 historias y 40 tareas), los enlaza como sub-issues y registra las dependencias. Es re-ejecutable: no duplica issues con el mismo título.

Si cambias `backlog/backlog.yaml` después de crear los issues:

```bash
python scripts/crear_backlog.py --repo <usuario>/<repositorio> --actualizar   # reescribe títulos, cuerpos y labels
python scripts/crear_backlog.py --vista-previa                                # regenera backlog/vista_previa.md
```

## Métricas del Project

El workflow [`metricas.yml`](.github/workflows/metricas.yml) ejecuta `scripts/metricas_project.py` cada hora en días hábiles. Llena *Puntos*, *Épica*, *Fecha inicio*, *Fecha objetivo* y *Completado %* de cada issue, y mantiene los marcadores «📈 Plan/Real acumulado · Sprint N» del gráfico de avance en *Insights*.

Necesita el secret **`PROJECT_TOKEN`**: un token *classic* con los scopes `repo` y `project` (*Settings → Secrets and variables → Actions*). Se puede ejecutar a mano:

```bash
python scripts/metricas_project.py --owner <usuario> --project 1
```

## Puesta en marcha

Requisitos: [uv](https://docs.astral.sh/uv/getting-started/installation/). 
uv instala por su cuenta la versión de Python del proyecto (3.12, según `.python-version`).

```bash
uv sync  # crea .venv e instala las dependencias exactas de uv.lock
cp .env.example .env  # luego completa .env con tus credenciales (nunca se sube al repositorio)
```

Verificación (los mismos pasos que ejecuta la CI en cada PR):

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest -m "not integration"
```

La puesta en marcha de Odoo con docker se agrega en su propia tarea.

### Odoo (Docker)

Odoo Community **20.0** (imagen `odoo:20.0-20261203`) con PostgreSQL **17** (`postgres:17.12-bookworm`).

Requisitos: Docker con Docker Compose (en macOS, [Colima](https://github.com/abiosoft/colima) o Docker Desktop) y al menos **4 GB de RAM** asignados a Docker.

1. Completa en `.env` las variables `POSTGRES_PASSWORD`, `ODOO_DB` y `ODOO_ADMIN_PASSWORD` (ver `.env.example`).
2. Levanta los servicios:

```bash
docker compose up -d
```

El primer arranque crea la base `ODOO_DB` con idioma `es_CL`, país Chile (moneda CLP y localización chilena) y los módulos CRM (`crm`) y Facturación (`account`); tarda 1–2 minutos. Odoo queda en http://localhost:8069 (solo accesible desde este equipo), usuario `admin`.

Comandos útiles:

```bash
docker compose ps -a              # estado de los servicios (odoo-init debe terminar con "Exited (0)")
docker compose logs -f odoo       # logs del servidor
docker compose stop               # detiene los servicios sin borrar datos
```

Reiniciar desde cero (**borra la base y todos los datos de Odoo**):

```bash
docker compose down -v
docker compose up -d
```

### Usuario técnico de la API (`agente_api`)

El código opera sobre Odoo con la **API JSON-2** y la API key de un usuario técnico con permisos
mínimos (sin eliminar, sin ajustes ni administración de usuarios). Para crearlo y configurar sus
permisos, sigue «Cómo reproducir» en [ADR-005](docs/decisiones/ADR-005-odoo-api.md). Después
completa `ODOO_USER` y `ODOO_API_KEY` en `.env` y verifica:

```bash
uv run python scripts/probar_api_odoo.py  # debe terminar con "20/20 verificaciones correctas"
```

### Datos ficticios (`scripts/seed_odoo.py`)

Carga 30 empresas chilenas con RUT válido, sus contactos, 40 oportunidades (12 ganadas),
10 facturas (5 publicadas) y 2 productos. Incluye un cliente con una instrucción maliciosa
en sus notas para la prueba de inyección (ver `data/registros_prueba.json`).

Usa una API key **del admin** en `ODOO_SEED_API_KEY`, porque `agente_api` no puede crear
productos. Genérala con vencimiento corto y úsala solo para este script.

```bash
uv run python scripts/seed_odoo.py  # idempotente: si se repite, no duplica registros
```

Los datos salen de una semilla fija, así que son los mismos en cada equipo. El script solo
crea y publica: nunca elimina.

### Servidores MCP (`config/mcp_servers.yaml`)

Declara qué servidores MCP lanza el gateway y qué herramientas expone cada uno. Para
deshabilitar una herramienta, quítala de `tools` y reinicia: deja de publicarse sin cambiar
código. Solo se aceptan servidores propios (`uv run python -m mcp_servers.<módulo>`).

El archivo se valida al iniciar (`src/common/config.py`). Si un campo es desconocido o tiene
un valor inválido, el arranque se detiene con un mensaje que indica el campo, por ejemplo:

```text
config/mcp_servers.yaml: configuración inválida
  - servers.crm.tool: campo desconocido
```

**Servidor de CRM** (`mcp_servers.crm`): consulta Odoo con el usuario técnico `agente_api`.

| Herramienta | Qué devuelve |
|---|---|
| `crm.buscar_clientes(texto, limite=10)` | Empresas por nombre o RUT (con o sin puntos) |
| `crm.obtener_cliente(cliente_id)` | Detalle, dirección, notas (texto plano) y contactos |
| `crm.listar_oportunidades(cliente_id, etapa=None)` | Oportunidades activas; etapa `nueva`, `calificada`, `propuesta` o `ganada` |
| `crm.crear_oportunidad(cliente_id, nombre, monto_esperado, etapa=None)` | Crea una oportunidad (por defecto en `nueva`); el monto debe ser mayor que 0 |
| `crm.actualizar_oportunidad(oportunidad_id, etapa=None, monto_esperado=None, nota=None)` | Cambia la etapa o el monto, y agrega la nota al historial (chatter) |
| `crm.eliminar_oportunidad(oportunidad_id)` | Declarada pero **sin política**: el gateway la bloquea y Odoo tampoco permite eliminar a `agente_api` |

Cada respuesta incluye `odoo_refs` (por ejemplo `res.partner:12`, `crm.lead:44`,
`mail.message:700`) para la auditoría. Con la política de `agente-comercial`, crear y
actualizar son de riesgo medio, y mover una oportunidad a `ganada` sube a riesgo alto, que
requiere aprobación. Las pruebas de integración de escritura (CRM y Facturación) usan la
empresa `PRUEBA-INT-CRM` de `tests/odoo_test_data.py` (con RUT ficticio y giro, para poder
publicar facturas); archivan las oportunidades y cancelan las facturas que crean. La prueba de
aprobación (`test_approval_flow_integration.py`) publica una factura, así que cada corrida
consume un número de folio de la serie ficticia.

**Servidor de Facturación** (`mcp_servers.invoicing`):

| Herramienta | Qué hace |
|---|---|
| `facturacion.consultar_facturas(cliente_id=None, estado=None, limite=20)` | Facturas de venta con número, montos, estado (`borrador`, `publicada`, `cancelada`) y estado de pago |
| `facturacion.crear_borrador_desde_oportunidad(oportunidad_id, monto_esperado)` | Borrador para el cliente de una oportunidad **ganada**, con una línea por su monto más IVA 19 % |
| `facturacion.validar_factura(factura_id, monto_total)` | Publica (emite) una factura en **borrador** si su total sigue siendo `monto_total`: Odoo le asigna número |

- Si la oportunidad no está ganada, si ya tiene factura o si `monto_esperado` no coincide con
  Odoo, no crea nada y explica el motivo.
- `monto_esperado` es obligatorio porque la política lo usa para el riesgo: hasta 5.000.000 CLP
  es medio y, sobre ese monto, alto (requiere aprobación). Como el servidor lo verifica contra
  la oportunidad, el agente no puede declarar un monto menor para evitar la aprobación.
- La factura guarda `crm.lead:<id>` en su origen (`invoice_origin`).
- `validar_factura` siempre es de riesgo alto y exige `justificacion`: el agente no puede
  emitir una factura por sí mismo; queda pendiente hasta que un supervisor la aprueba (ver
  «Flujo de aprobación»).
- `monto_total` (con IVA, de `consultar_facturas`) queda en la solicitud, así que el supervisor
  ve qué monto aprueba. Al ejecutarse, el servidor relee la factura: si su total ya no es ese
  (alguien la editó mientras esperaba la aprobación), no la publica (amenaza GW-03, #86).
- Si la factura no existe, no está en borrador, su total cambió u Odoo rechaza publicarla (por
  ejemplo, porque al cliente le falta el RUT o el giro), no cambia nada y explica el motivo.

Cada servidor se construye con `mcp_servers.common.build_server(nombre, funciones)`: recibe
todas las funciones que implementa y registra solo las listadas en `tools`. Si una herramienta
declarada no está implementada, el servidor no arranca. Habilitar o deshabilitar una
herramienta es editar una línea del YAML y reiniciar (el reinicio toma menos de 2 segundos).

### Gateway (`uv run python -m gateway`)

Servidor MCP agregador: lanza cada servidor de `config/mcp_servers.yaml` como subproceso stdio y
publica sus herramientas con prefijo (`crm.buscar_clientes`) en `http://127.0.0.1:8080/mcp`
(Streamable HTTP). El agente se identifica con el encabezado `X-Agent-Id`; sin él, no ve
herramientas y sus invocaciones se rechazan. A cada herramienta se le agrega el parámetro
opcional `justificacion`.

Cada agente ve solo las herramientas que le permite `config/policies.yaml`, y toda invocación se
evalúa aunque no se haya listado. Según el riesgo: **bajo** se ejecuta; **medio** se ejecuta y
el resultado lleva `gobernanza/revision_sugerida` en `_meta`; **alto** no se ejecuta: queda
pendiente de aprobación (ver «Flujo de aprobación»). Lo no permitido recibe el mismo mensaje que
una herramienta inexistente, sin detalles de la política.

```bash
uv run python -m gateway                   # inicia el gateway en 127.0.0.1:8080
curl -s http://127.0.0.1:8080/health       # estado de cada servidor MCP
```

Si un servidor no arranca o cae, el gateway sigue funcionando sin sus herramientas y responde
con un error controlado. La configuración opcional (`GATEWAY_*`) está en `.env.example`.

**Cola de aprobaciones** (`src/gateway/approvals.py`, #39): guarda las solicitudes de acciones de
riesgo alto en SQLite (`data/gateway.db`, que git ignora; ver
[ADR-004](docs/decisiones/ADR-004-sqlite.md)). No requiere instalar nada: el archivo y la tabla
`approvals` se crean solos la primera vez. Estados de una solicitud:

```text
pendiente ─┬─> aprobada ─┬─> ejecutada
           │             └─> fallida
           ├─> rechazada
           └─> expirada   (si nadie decide en 24 h; GATEWAY_APPROVAL_TTL_HOURS)
```

Solo se decide sobre una solicitud `pendiente`: no se puede aprobar una rechazada o expirada, ni
decidir dos veces, aunque el gateway y el CLI de supervisores escriban a la vez. Los argumentos
se guardan enmascarados.

**Flujo de aprobación** (#40):

1. El agente invoca una acción de riesgo alto (por ejemplo, `facturacion.validar_factura`). El
   gateway crea la solicitud y responde, sin ejecutar nada:
   `{"estado": "pendiente_aprobacion", "solicitud_id": "...", "mensaje": "..."}`.
2. Un supervisor revisa y decide con el CLI de aprobaciones (#41), con el gateway en ejecución:

   ```bash
   uv run python -m gateway.approvals list                  # pendientes (--estado todas: todas)
   uv run python -m gateway.approvals show 8315a1           # contexto completo; basta un prefijo del id
   uv run python -m gateway.approvals approve 8315a1 --user "Ana" --comment "OC recibida"
   uv run python -m gateway.approvals reject 8315a1 --user "Ana" --comment "Falta la OC"
   ```

   `approve` y `reject` muestran la solicitud completa (agente, herramienta, riesgo,
   justificación y argumentos enmascarados) y piden confirmación (`--yes` la omite). La
   decisión se aplica **a través del gateway** con su API interna
   (`POST /api/approvals/<id>/approve` o `.../reject`, cuerpo `{"user", "comment"}`); el CLI
   nunca habla con Odoo. Si el gateway no está en ejecución, no cambia nada y lo indica.

   Al aprobar, el gateway ejecuta la invocación original en el servidor MCP y la solicitud
   queda `ejecutada` (con el resultado) o `fallida` (con el error). Al rechazar, no se ejecuta
   nada. La API responde 404 si la solicitud no existe y 409 si ya no está pendiente.
3. El agente consulta el estado con la herramienta del gateway
   `gobernanza.consultar_solicitud(solicitud_id)`, de riesgo bajo, disponible para todo agente
   con política. Cada agente solo ve sus propias solicitudes.

La API de aprobaciones no tiene autenticación: solo escucha en el equipo local y el agente no
puede invocarla (solo habla MCP). La autenticación y los roles llegan con el panel (RS-AUT-01).

### Políticas de los agentes (`config/policies.yaml`)

Define qué herramientas puede usar cada agente (identificado por `X-Agent-Id`) y con qué
riesgo: `bajo`, `medio` o `alto`. Lo que no está declarado queda **denegado** (`default: deny`).

- `extends` selecciona plantillas de `config/policies/base/` (`solo_lectura`,
  `comercial_estandar`, `facturacion_supervisada`), que se fusionan en orden. Lo declarado en
  `agents` las ajusta: reemplaza la política de una herramienta o, con `null`, la quita.
- `escalate_if` sube el riesgo según un argumento, por ejemplo
  `{field: monto_total, gt: 5000000, to: alto}`.
- `require_justification: true` bloquea la invocación si el agente no explica el motivo.
- `deny_if` bloquea la invocación si un argumento cumple la condición (misma sintaxis que
  `escalate_if`, sin `to`), por ejemplo `{field: monto_esperado, gt: 1000000000}`. Si el valor
  no se puede comparar (texto en vez de número), también bloquea.

**Bloqueo y registro (#42).** Una herramienta sin política (aunque exista, como
`crm.eliminar_oportunidad`), una inexistente o una invocación vetada por `deny_if` reciben la
misma respuesta: «La acción no está permitida por la política de la organización.». Así el
agente no puede sondear qué herramientas hay ni qué condición lo bloqueó. Sin justificación,
la respuesta pide una.

**Traza de auditoría (#47).** Cada decisión del gateway (`permitida`, `bloqueada`,
`pendiente`, `aprobada`, `rechazada`, `ejecutada`, `fallida`) se agrega a la tabla `audit_log`
de `data/gateway.db` (`GATEWAY_DB_PATH`) con fecha (UTC), agente, herramienta, argumentos,
registros de Odoo tocados (`odoo_refs`), riesgo, decisión, motivo, aprobador y solicitud. La
justificación del agente no se guarda en la traza (queda en la solicitud de aprobación).

- Es de **solo inserción**: *triggers* de SQLite rechazan `UPDATE` y `DELETE`.
- Está **encadenada**: `hash = SHA-256(prev_hash + JSON canónico de la fila sin hash)`, y la
  primera fila parte de 64 ceros. Una alteración que eluda los *triggers* rompe la cadena.
- Los RUT, correos, teléfonos y direcciones que detecta `config/masking.yaml` se reemplazan por
  `[rut]`, `[email]`, `[phone]` o `[address]` antes de guardarse.

**Consulta de la traza (#48).** El auditor filtra por fecha, agente, herramienta y decisión,
de la entrada más reciente a la más antigua, con el CLI (lee `data/gateway.db`, con o sin el
gateway en ejecución) o con la API del gateway:

```bash
uv run python -m gateway.audit list --decision bloqueada
uv run python -m gateway.audit list --desde 2026-12-01 --hasta 2026-12-04 --agente agente-comercial
uv run python -m gateway.audit list --herramienta facturacion.validar_factura --limite 20 --offset 20
uv run python -m gateway.audit list --json            # mismo formato que la API
curl "http://127.0.0.1:8080/api/audit?decision=bloqueada&limite=50"
```

- Fechas `AAAA-MM-DD` o ISO 8601, en UTC si no traen zona; `hasta` incluye el día indicado.
- `list` y `verify` abren la base solo para lectura (`--db` para otra ruta) y no la crean:
  si no existe o no es una base SQLite, responden con un error y salen con 2.
- `limite` va de 1 a 1000 (100 por defecto) y `offset` salta entradas; la respuesta trae el
  `total` que cumple el filtro. Un filtro inválido responde 400.
- Cada entrada muestra fecha, agente, herramienta, argumentos, registros de Odoo, riesgo,
  decisión, motivo, aprobador, solicitud y hashes, tal como están guardados: sin datos
  sensibles en claro. La consulta solo lee la traza.
- Como la API de aprobaciones, `GET /api/audit` solo escucha en `127.0.0.1` y no autentica
  (riesgo aceptado GW-11 de `docs/amenazas.md`). En el panel, la vista de traza exige rol
  auditor o administrador (#52).

**Verificación de integridad (#49).** Recalcula la cadena y confirma que la traza está íntegra
o indica desde qué entrada (`seq`) se rompe: filas modificadas, borradas, insertadas o
reordenadas. Abre la base solo para lectura. Devuelve 0 si está íntegra, 1 si fue alterada y 2
si no se pudo abrir la base.

```bash
uv run python -m gateway.audit verify                    # GATEWAY_DB_PATH o data/gateway.db
uv run python -m gateway.audit verify --ancla 42:<hash>  # además, la entrada 42 con ese hash
```

Quien reescriba el archivo y recalcule todos los hashes desde una entrada hasta el final (o
borre las últimas) deja una cadena coherente. Por eso, al terminar, la verificación imprime un
**ancla** (`seq:hash` de la última entrada): guardada fuera de la base, en la siguiente
verificación con `--ancla` delata esas manipulaciones. Desde el código:
`gateway.audit.verify_chain(conn)` devuelve `VerificationResult(ok, first_broken_seq, detail,
checked, last_hash)`, que también usa la vista de traza del panel (#52).

El archivo se valida al iniciar (`src/gateway/policy.py`), y una herramienta que no existe en
`config/mcp_servers.yaml` produce una advertencia.

### Panel web (`/panel`)

El gateway monta el panel de supervisores y auditores en `http://127.0.0.1:8080/panel` (#50).
Requiere `PANEL_SECRET_KEY` en `.env` (mínimo 32 caracteres); sin ella el gateway arranca sin
panel y lo advierte en el log.

Los usuarios viven en `config/users.yaml`, con la contraseña cifrada con bcrypt y un rol
(`supervisor`, `auditor` o `admin`). Para crear o actualizar uno (pide la contraseña sin
mostrarla, mínimo 12 caracteres):

```bash
uv run python scripts/crear_usuario.py ana.supervisora supervisor
```

- Sin sesión, toda página redirige a `/panel/login`.
- Los roles se verifican en el servidor en cada ruta (`require_role(...)`): por ejemplo, un
  auditor que abre `/panel/aprobaciones` recibe 403.
- La sesión es una cookie firmada (`HttpOnly`, `SameSite=Strict`) que expira tras 30 minutos
  de inactividad (`PANEL_SESSION_MINUTES`). Los formularios llevan token CSRF.
- Tras 5 intentos fallidos el usuario queda bloqueado 15 minutos (`PANEL_MAX_FAILED_LOGINS`,
  `PANEL_LOCKOUT_MINUTES`).
- Inicio y cierre de sesión, fallos, bloqueos y accesos denegados quedan en el log
  `panel.auditoria`, sin contraseñas.

**Traza en el panel (#52).** Auditores y administradores abren `/panel/traza` (un supervisor
recibe 403). Muestra la traza del gateway en ejecución, de la entrada más reciente a la más
antigua, con los mismos filtros que `GET /api/audit` (desde, hasta, agente, herramienta y
decisión) y 50 entradas por página:

- **Exportar a CSV** descarga todas las entradas que cumplen el filtro (no solo la página). Una
  celda que empieza con `=`, `+`, `-` o `@` va precedida de `'`, para que la hoja de cálculo no
  la ejecute como fórmula.
- **Verificar integridad** ejecuta `verify_chain` (#49): muestra «Traza íntegra» con el ancla
  para la próxima vez, o «TRAZA ALTERADA desde la entrada N» con el motivo. El campo *Ancla*
  (opcional, `SEQ:HASH`) detecta además las entradas borradas al final o una cadena recalculada.
- Las entradas se muestran tal como están guardadas (datos sensibles como tokens) y nada
  modifica la traza. Cada exportación y verificación queda en el log `panel.auditoria`.

### Proveedor del modelo (`src/agent/providers`)

El agente habla con el modelo a través de la interfaz `LLMProvider`. `LLM_PROVIDER=gemini` usa
`GeminiProvider` (SDK `google-genai`) con `GEMINI_API_KEY` y `GEMINI_MODEL` de `.env`. El modelo
solo *propone* invocaciones de herramientas: el agente las envía al gateway, que decide.

- Todo lo enviado al modelo queda en `logs/llm_outbound.jsonl`, una línea JSON por solicitud.
- Ante límite de tasa (429) reintenta con espera exponencial (2 s, 4 s, 8 s) y luego muestra un
  mensaje claro.
- Las pruebas unitarias usan `FakeProvider` y no consumen cuota. La prueba contra Gemini real
  es de integración:

```bash
uv run pytest -m integration tests/integration/test_gemini_provider_integration.py   # una solicitud a Gemini
```


### Agente (`uv run python -m agent`)

Consola de conversación que solo conoce la dirección del gateway: nunca se conecta a Odoo ni a
los servidores MCP. Con el gateway en ejecución, en otra terminal:

```bash
uv run python -m agent --agent-id agente-comercial
```

- Por cada mensaje: pide al gateway las herramientas de su política, envía la conversación al
  modelo y, si este propone invocaciones, las envía al gateway con su `justificacion` y devuelve
  los resultados al modelo hasta obtener la respuesta.
- Muestra cada herramienta usada con su riesgo (`→ crm.listar_oportunidades (riesgo bajo)`).
- Comandos: `/herramientas` lista las disponibles; `/salir` o Ctrl+D termina.
- El prompt de sistema está en `config/agent_prompt.md`. Se ajusta con variables `AGENT_*` en
  `.env`: `AGENT_GATEWAY_URL`, `AGENT_MAX_TOOL_ITERATIONS` (5 rondas de herramientas por mensaje)
  y `AGENT_GATEWAY_TIMEOUT`.
- Si el modelo o el gateway fallan, muestra el error y la conversación sigue como antes del
  mensaje, así que basta con reintentar.
