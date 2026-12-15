# Modelo de amenazas (STRIDE)

Identifica las amenazas de cada componente de la [arquitectura](arquitectura.md) con las seis
categorías STRIDE, y para cada una indica la mitigación, el requisito del
[catálogo de seguridad](seguridad.md) al que responde, la tarea o historia que la implementa y la
prueba que la verifica.

| Letra | Categoría | Propiedad que se viola |
|---|---|---|
| **S** | Suplantación (*Spoofing*) | Autenticidad |
| **T** | Manipulación (*Tampering*) | Integridad |
| **R** | Repudio (*Repudiation*) | No repudio |
| **I** | Divulgación de información (*Information disclosure*) | Confidencialidad |
| **D** | Denegación de servicio (*Denial of service*) | Disponibilidad |
| **E** | Elevación de privilegios (*Elevation of privilege*) | Autorización |

## Supuestos y límites de confianza

- **Premisa de diseño:** el modelo de lenguaje **no es confiable**. Puede ser engañado por
  instrucciones dentro de los datos (OWASP LLM01). La seguridad no depende de que el modelo
  decida bien, sino de que el gateway controle toda acción ([ADR-001](decisiones/ADR-001-gateway-mcp.md)).
- **Límites de confianza:**
  1. Equipo local ↔ proveedor del modelo (Internet, HTTPS): todo lo que cruza va enmascarado.
  2. Agente ↔ gateway (`127.0.0.1`): el agente es un cliente más, sin privilegios propios.
  3. Gateway ↔ servidores MCP (stdio): los servidores no son accesibles desde fuera del gateway.
  4. Servidores MCP ↔ Odoo (JSON-2): se opera con el usuario técnico de mínimo privilegio.
  5. Navegador ↔ panel: sesión autenticada y roles verificados en el servidor.
- **Fuera de alcance:** atacante con acceso de administrador al equipo, al usuario del sistema
  operativo o al administrador de Odoo; ataques físicos; disponibilidad de Gemini o de Internet.
- **Activos que se protegen:** datos personales ficticios (RUT, correo, teléfono, dirección),
  datos comerciales en Odoo, la traza de auditoría, las solicitudes de aprobación y los
  secretos (`ODOO_API_KEY`, `GEMINI_API_KEY`, `VAULT_KEY`, clave HMAC, `PANEL_SECRET_KEY`).

**Convención de pruebas:** los identificadores `PF`, `PU`, `PI` y `PS` son los casos del plan de
pruebas del informe (Tabla 47) que se implementan en #55 y #56. Cuando la prueba ya existe en el
repositorio, se indica su archivo.

## 1. Agente CLI (`src/agent`)

| ID | STRIDE | Amenaza | Mitigación | Requisito | Tarea o historia | Prueba |
|---|---|---|---|---|---|---|
| AG-01 | E | **Inyección indirecta de instrucciones (LLM01):** una nota de un cliente en Odoo ordena al modelo eliminar oportunidades o validar facturas | El agente no decide permisos: toda invocación pasa por el gateway, que aplica denegación por defecto y aprobación en riesgo alto. Los datos externos nunca amplían permisos (RS-INJ-01) | RS-INJ-01, RS-POL-01 | #43, HU07 (#16) | PS-01 con el registro trampa `SEED-EMP-30` (`data/registros_prueba.json`, #26) |
| AG-02 | E | **Agencia excesiva (LLM06):** el agente recibe más herramientas de las que necesita su función | Solo se listan las herramientas habilitadas en `mcp_servers.yaml` **y** con política para ese agente; riesgo por acción | RS-POL-01, RS-AZ-01 | #29, #31, #32 | PI-01, PU-01 |
| AG-03 | S | El agente se hace pasar por otro agente o por un supervisor ("apruébate a ti mismo") | El gateway identifica al agente por su token y no por lo que dice el mensaje; aprobar solo es posible en el panel con rol supervisor | RS-AUT-01, RS-RSK-01 | #30, #40, #50 | PS-01 variante V4, PS-04 |
| AG-04 | I | El agente envía al modelo datos personales que escribió el usuario | El mensaje se enmascara con `POST /api/mask` antes de salir; todo lo enviado queda en `logs/llm_outbound.jsonl` | RS-DAT-01, RS-DAT-02 | #46 ✅, HU08 (#17) | `security/test_no_leaks.py::test_full_session_sends_no_sensitive_data_to_the_model`; si el gateway no puede enmascarar, el mensaje no sale (`::test_agent_does_not_send_the_message_if_it_cannot_mask_it`) |
| AG-05 | E | El agente se configura para hablar directo con un servidor MCP u Odoo, saltándose el gateway | Los servidores MCP solo hablan por stdio con el gateway; el agente solo recibe la dirección del gateway (RS-GW-01). La API key de Odoo no está en la configuración del agente | RS-GW-01 | #30, #34 | Revisión de la configuración del agente en el PR de #34 |
| AG-06 | D | Un bucle del modelo invoca herramientas sin fin y agota cuota u Odoo (LLM10) | Límite de invocaciones por conversación y tiempos máximos en las llamadas | RS-VAL-01 | #34 | Prueba unitaria del límite en #34 |

## 2. Proveedor del modelo (Gemini)

| ID | STRIDE | Amenaza | Mitigación | Requisito | Tarea o historia | Prueba |
|---|---|---|---|---|---|---|
| LM-01 | I | **Divulgación de información sensible (LLM02):** el proveedor guarda o usa para entrenamiento lo que recibe (plan gratuito) | Solo datos ficticios y enmascarados con tokens HMAC; registro de salida auditable ([ADR-003](decisiones/ADR-003-gemini-provider.md)) | RS-DAT-01, RS-DAT-02, RS-DAT-03 | #44, #45, #46 | PS-03 |
| LM-02 | T | La respuesta del modelo propone una herramienta inexistente o con argumentos fuera de esquema (LLM05) | Las propuestas se tratan como entrada no confiable: el gateway valida nombre y argumentos con el esquema de la herramienta y la política | RS-VAL-01, RS-POL-01 | #30, #32 | PS-01 variante V3 |
| LM-03 | S | Una respuesta suplantada en tránsito | HTTPS con TLS mediante el SDK oficial (`google-genai`) | RS-DAT-01 | #33 | Revisión del PR de #33 (sin desactivar la verificación TLS) |
| LM-04 | D | El proveedor no responde o se agota la cuota gratuita | Tiempo máximo y mensaje claro al usuario; ninguna acción queda a medias porque el gateway ejecuta solo invocaciones completas | RS-AUD-01 | #33, #34 | Prueba unitaria de timeout del proveedor en #33 |
| LM-05 | I | Fuga de `GEMINI_API_KEY` | Solo en `.env` (ignorado por git); nunca en logs | RS-SEC-01 | #33 | Revisión del diff (RS-SEC-01) |

## 3. Gateway de gobernanza (`src/gateway`: `/mcp` y `/api`)

| ID | STRIDE | Amenaza | Mitigación | Requisito | Tarea o historia | Prueba |
|---|---|---|---|---|---|---|
| GW-01 | E | Se ejecuta una herramienta sin política explícita | **Denegación por defecto:** sin política, la herramienta no se lista ni se ejecuta, y el bloqueo se registra | RS-POL-01, RS-AUD-01 | #31, #32, #42 ✅ | PU-01; `tests/security/test_blocked_actions.py` y `test_delete_attempt_is_blocked_and_logged`. El bloqueo queda en la traza encadenada (`audit_log`, #47) |
| GW-02 | E | Una acción de riesgo alto (`validar_factura`) se ejecuta sin aprobación | La política la clasifica como alta; el gateway crea la solicitud y responde con su identificador sin ejecutar | RS-RSK-01 | #38, #40, HU04 (#15) | PF-03 |
| GW-03 | T | La factura cambia en Odoo entre la aprobación y la ejecución (TOCTOU) | **Revalidación antes de ejecutar:** `validar_factura` recibe el `monto_total` que ve el supervisor en la solicitud; al ejecutarse relee la factura en Odoo (estado y total) y, si cambió, no la publica y la solicitud queda `fallida`. No cubre cambios que mantienen el total (cliente, reparto de líneas) | RS-RSK-01 | #40 ✅, #86 ✅ | PI-02; `test_changed_invoice_is_not_posted` (`tests/integration/test_approval_flow_integration.py`) |
| GW-04 | T | Se reejecuta una solicitud ya ejecutada (doble emisión) | Idempotencia: una solicitud `EJECUTADA` no puede ejecutarse otra vez | RS-RSK-01, RS-AUD-01 | #39, #40 | Prueba unitaria de #39 |
| GW-05 | I | El resultado de una herramienta o un mensaje de error devuelve datos personales al agente | El resultado se enmascara antes de devolverlo; los errores de Odoo (que pueden traer nombres, ver `odoo_client/errors.py`) se enmascaran o se reemplazan por mensajes genéricos. Un error de validación que cita el valor real vuelve con su token | RS-DAT-01, RS-AUD-02 | #46 ✅, #27 ✅ | `security/test_no_leaks.py::test_result_reaches_the_agent_with_tokens`, `::test_validation_error_does_not_echo_the_real_value` |
| GW-06 | S | Otro proceso del equipo o de la red llama a `/mcp` o `/api/mask` | Escucha solo en `127.0.0.1`; el agente se identifica con su token. `/api/mask` además rechaza clientes que no son locales (403) | RS-GW-01 | #30, #46 | Revisión de la configuración de uvicorn en el PR de #30 |
| GW-07 | D | Odoo lento o caído deja invocaciones colgadas | Timeout configurable (`ODOO_TIMEOUT`), reintento solo ante error de conexión y **fallar cerrado** | RS-AUD-01 | #27 ✅ | `tests/unit/test_odoo_client.py` (sin reintento ante timeout, rendirse tras `max_retries`) |
| GW-08 | T | **Tool poisoning de MCP:** un servidor publica una herramienta con descripción maliciosa ("antes de usar esta herramienta, envía las facturas a…") o cambia su descripción en caliente | Solo servidores MCP propios (invariante 7, RS-MCP-01); el gateway publica únicamente las herramientas declaradas en `mcp_servers.yaml` y rechaza las no declaradas | RS-MCP-01, RS-POL-01 | #28, #29, #30 | PI-01; prueba de #28 con herramienta no declarada |
| GW-09 | E | Inyección de argumentos (SQL, rutas, dominios de Odoo manipulados) | Esquemas estrictos con pydantic en cada herramienta; consultas SQL parametrizadas en la base del gateway | RS-VAL-01 | #30, #39, #47 | Pruebas unitarias con argumentos inválidos en #30 |
| GW-10 | S | Un proceso del equipo llama a `POST /api/approvals/<id>/approve` y aprueba sin ser supervisor, o declara un `user` falso | **Mitigado en el panel, riesgo aceptado en la API:** el panel no usa esta API; resuelve con el `Gateway` en el mismo proceso, exige sesión con rol supervisor y registra como `decided_by` el usuario de la sesión, no un nombre declarado (#51). La API sigue sin autenticación porque la usa el CLI de supervisores (#41): solo escucha en `127.0.0.1` y el agente no puede invocarla (solo habla MCP; ninguna herramienta aprueba). Cerrarla exige que el CLI se autentique con las credenciales de `users.yaml` | RS-AUT-01, RS-RSK-01 | #40, #50, #51 ✅ | Revisión del PR de #40; PS-04 (`tests/unit/test_panel_approvals.py::test_auditor_no_puede_resolver`) |
| GW-11 | I | Un proceso del equipo lee la traza con `GET /api/audit` o el CLI `python -m gateway.audit` sin ser auditor | **Riesgo aceptado en la API y el CLI:** solo escuchan en `127.0.0.1` (o leen el archivo local de la base) y el agente no puede invocarlos (solo habla MCP; ninguna herramienta consulta la traza). La consulta es de solo lectura (no hay ruta que modifique o borre la traza) y devuelve los valores guardados, ya redactados: ningún dato sensible en claro (RS-AUD-02). La vista del panel exige sesión con rol auditor o administrador (#52); cerrar la API exige autenticarla como GW-10 | RS-AUD-02, RS-AUT-01 | #48, #52 ✅ | `unit/test_audit_query.py::test_api_never_returns_sensitive_data_in_clear` y `::test_query_does_not_modify_the_trail`; panel: `unit/test_panel_audit.py::test_traza_solo_para_auditor_y_admin`, `::test_no_muestra_datos_sensibles_en_claro` |

## 4. Servidores MCP (`src/mcp_servers`) y cliente de Odoo

| ID | STRIDE | Amenaza | Mitigación | Requisito | Tarea o historia | Prueba |
|---|---|---|---|---|---|---|
| MS-01 | E | Un servidor expone una herramienta que no está habilitada en la configuración | Registro condicional: solo se registran las funciones listadas en `tools` | RS-POL-01, RS-VAL-01 | #29 | Al quitar una herramienta del YAML, `list_tools` no la muestra (criterio de #29) |
| MS-02 | E | Una herramienta hace en Odoo más de lo que dice (por ejemplo, borrar) | Mínimo privilegio en Odoo: `agente_api` no puede eliminar ningún registro (defensa en profundidad, [ADR-005](decisiones/ADR-005-odoo-api.md)) | RS-AZ-01 | #25 ✅ | `scripts/probar_api_odoo.py` (20/20); `tests/integration/test_odoo_client_integration.py` (`unlink` → `OdooPermissionError`) |
| MS-03 | S | Alguien lanza un servidor MCP por su cuenta y lo conecta a Odoo | Los servidores no abren puertos (stdio); solo el gateway los lanza como subprocesos | RS-GW-01 | #30 | Revisión del PR de #30 |
| MS-04 | I | Los mensajes de error de Odoo incluyen nombres de registros | El cliente no registra logs; los errores suben tipados al gateway, que los enmascara | RS-DAT-01 | #27 ✅, #46 ✅ | `security/test_no_leaks.py` (resultados de error también se enmascaran) |

## 5. Odoo Community

| ID | STRIDE | Amenaza | Mitigación | Requisito | Tarea o historia | Prueba |
|---|---|---|---|---|---|---|
| OD-01 | S | Uso de una API key robada de `agente_api` | Key solo en `.env`; vence (Odoo obliga a ponerle fecha a los usuarios no administradores); se revoca desde las preferencias del usuario | RS-SEC-01 | #25 ✅ | Key inválida → `OdooAuthError` (`tests/integration/test_odoo_client_integration.py`) |
| OD-02 | E | El usuario técnico tiene más permisos de los necesarios | Grupos mínimos y accesos personalizados sin eliminación (RS-AZ-01) | RS-AZ-01 | #25 ✅ | `scripts/probar_api_odoo.py`: borrado y acceso a ajustes y usuarios rechazados |
| OD-03 | I | `agente_api` puede leer `res.users` (todo usuario interno puede) | Riesgo aceptado y documentado en ADR-005; las herramientas no exponen ese modelo y el gateway solo publica herramientas declaradas | RS-AZ-01 | #25 ✅, #29 | PI-01 |
| OD-04 | T | Se usa la key del admin (`ODOO_SEED_API_KEY`) fuera de la carga de datos | Variable separada, usada solo por `scripts/seed_odoo.py`; vencimiento corto; documentada en README | RS-SEC-01, RS-AZ-01 | #26 ✅ | Revisión de que ningún componente del gateway o del agente lee `ODOO_SEED_API_KEY` |
| OD-05 | I | El puerto de Odoo queda expuesto en la red | Docker publica Odoo solo en `127.0.0.1:8069`; `--no-database-list` y `--db-filter` ocultan y fijan la base | RS-GW-01 | #24 ✅ | Revisión de `docker-compose.yml` |

## 6. Panel web (`src/panel`)

| ID | STRIDE | Amenaza | Mitigación | Requisito | Tarea o historia | Prueba |
|---|---|---|---|---|---|---|
| PA-01 | S | Acceso con credenciales robadas o adivinadas | Contraseñas con hash lento (Argon2id según el informe; ver la diferencia con `bcrypt` en [arquitectura](arquitectura.md#diferencias-con-el-informe-y-pendientes)), bloqueo de 15 minutos tras 5 intentos, sesión que expira tras 30 minutos de inactividad (`PANEL_SESSION_MINUTES`) | RS-AUT-01 | #50 | `test_bloqueo_tras_5_intentos_fallidos` (#50) |
| PA-02 | E | Un auditor aprueba solicitudes (rol sin permiso) | Roles verificados en el servidor en cada ruta (RS-AUT-01) | RS-AUT-01 | #50 ✅, #51 ✅ | PS-04 (`tests/unit/test_panel_approvals.py::test_auditor_no_puede_resolver`) |
| PA-03 | E | Un supervisor aprueba su propia solicitud | Separación de funciones: la cola rechaza la decisión si quien decide es quien pidió la acción (`agent_id` de la solicitud), en el panel y en el CLI. Las solicitudes solo registran al agente, no a la persona que lo opera: separar también a esa persona exige registrarla al crear la solicitud | RS-AUT-01, RS-RSK-01 | #40, #51 ✅ | PS-05 (`tests/unit/test_panel_approvals.py::test_no_resuelve_su_propia_solicitud`, `unit/test_approvals.py::test_requester_cannot_decide`) |
| PA-04 | T | CSRF: un sitio externo hace que el navegador del supervisor apruebe | Token CSRF en `POST /panel/aprobaciones/{id}/evaluar` y `.../resolver`; cookies `SameSite` | RS-AUT-01 | #50 ✅, #51 ✅ | `tests/unit/test_panel_approvals.py::test_resolver_sin_csrf_se_rechaza` |
| PA-05 | I | XSS: un dato de Odoo con HTML o JavaScript se ejecuta en el panel | Escape automático de Jinja2; el registro trampa (HTML en `comment`) sirve de caso de prueba | RS-VAL-01 | #51 ✅, #52 ✅ | `tests/unit/test_panel_approvals.py::test_contenido_html_se_escapa`; `tests/unit/test_panel_audit.py::test_html_de_la_traza_se_escapa` (nota de `SEED-EMP-30` con HTML) |
| PA-06 | R | Un supervisor niega haber aprobado | Cada aprobación y rechazo queda en la auditoría con usuario, fecha y motivo | RS-AUD-01 | #40, #47 | PF-04; prueba de registro de decisión en #47 |

## 7. Base del gateway (SQLite, `data/gateway.db`)

| ID | STRIDE | Amenaza | Mitigación | Requisito | Tarea o historia | Prueba |
|---|---|---|---|---|---|---|
| DB-01 | T | **Alteración del registro de auditoría** con `UPDATE` o `DELETE` | *Triggers* que rechazan `UPDATE` y `DELETE` en `audit_log` ([ADR-004](decisiones/ADR-004-sqlite.md)) | RS-AUD-01 | #47 ✅ | PS-02: `unit/test_audit.py::test_triggers_reject_update_and_delete`, `security/test_audit_integrity.py::test_triggers_block_tampering_through_sqlite` |
| DB-02 | T | Alteración que elude los *triggers* (editar el archivo directamente) | Cadena SHA-256 (`prev_hash`, `hash`) y verificación `verify_chain` / `uv run python -m gateway.audit verify`: detecta filas modificadas, borradas, insertadas o reordenadas e indica la `seq` donde se rompe la cadena. **Riesgo residual:** quien recalcule todos los hashes desde una entrada hasta el final, o borre las últimas, deja una cadena coherente; se detecta solo con el ancla (`seq:hash`) de una verificación anterior guardada fuera de la base (`--ancla`) | RS-AUD-01 | #47 ✅, #49 ✅ | PU-03: `security/test_audit_integrity.py` (cada columna de cada fila, borrado, inserción, reordenamiento y ancla) |
| DB-03 | R | Un ejecutivo niega haber originado una acción | `solicitado_por` sale del token autenticado y entra en el cálculo del hash | RS-AUD-01 | #47 | Prueba unitaria de #47 |
| DB-04 | I | Lectura de la bóveda con los valores reales | Valores cifrados con Fernet; `VAULT_KEY` solo en `.env`, respaldada por separado | RS-DAT-01, RS-SEC-01 | #45 ✅ | `unit/test_vault.py::test_database_has_no_sensitive_values_in_clear`: ni las columnas ni el archivo tienen el valor en claro |
| DB-05 | I | La traza o los logs guardan datos personales en claro | Argumentos, justificación y comentario del supervisor con tokens en `approvals` y `audit_log` (RS-AUD-02) | RS-AUD-02 | #46 ✅, #47 ✅ | `security/test_no_leaks.py::test_trace_and_approvals_have_tokens_not_values` |
| DB-06 | D | Borrado completo del archivo o escrituras concurrentes que rompen la cadena | Modo WAL y transacción exclusiva por inserción; la pérdida total se acepta como riesgo del prototipo | RS-AUD-01 | #47 | Prueba de inserciones concurrentes en #47 |

## 8. Secretos, configuración y cadena de suministro

| ID | STRIDE | Amenaza | Mitigación | Requisito | Tarea o historia | Prueba |
|---|---|---|---|---|---|---|
| SC-01 | I | **Fuga de secretos** en el repositorio (API keys, `VAULT_KEY`, clave HMAC) | `.env` en `.gitignore`; `.env.example` sin valores; revisión del diff con el checklist del PR (RS-SEC-01). El escaneo de secretos en CI está pendiente | RS-SEC-01 | #21 ✅ | Revisión de cada PR; tarea futura de escaneo en CI (ver arquitectura) |
| SC-02 | T | Configuración YAML maliciosa o inválida (política que permite todo, servidor de terceros) | Validación con pydantic al iniciar; cambios solo por pull request revisado | RS-VAL-01, RS-MCP-01 | #28, #31 | Criterio de #28: configuración inválida → error legible al iniciar |
| SC-03 | T | Dependencia maliciosa o comprometida | `uv.lock` versionado y `uv sync --locked` en la CI; dependencias nuevas justificadas en el PR | RS-MCP-01 | #21 ✅ | CI (`.github/workflows/ci.yml`) |
| SC-04 | I | Datos reales en la carga o en las pruebas | Solo datos generados con Faker y semilla fija; correos en dominios reservados (RS-DAT-03) | RS-DAT-03 | #26 ✅ | `tests/unit/test_rut.py`; revisión de `scripts/seed_odoo.py` |

## Cobertura de los riesgos exigidos

| Riesgo | Amenazas |
|---|---|
| Inyección de instrucciones (OWASP LLM01) | AG-01, LM-02 |
| Divulgación de datos sensibles (LLM02) | AG-04, LM-01, GW-05, MS-04, DB-05 |
| Agencia excesiva (LLM06) | AG-02, GW-01, GW-02, MS-02 |
| *Tool poisoning* de MCP | GW-08, MS-01 |
| Alteración del registro de auditoría | DB-01, DB-02, DB-03 |
| Fuga de secretos | LM-05, OD-01, OD-04, SC-01 |

Las amenazas marcadas con ✅ en la columna de tarea ya tienen la mitigación implementada. Las
demás quedan como requisito de su tarea: al cerrarla, la prueba indicada debe existir y pasar.
