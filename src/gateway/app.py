"""Aplicación del gateway: servidor MCP agregador en ``/mcp`` (Streamable HTTP).

El agente se conecta solo aquí (RS-GW-01). Cada agente ve únicamente las herramientas que su
política le permite, y toda invocación pasa por ``Gateway.handle_call``, el punto único donde se
aplican las políticas (#31, #32) y se conectan las aprobaciones (#40), el enmascaramiento (#46)
y la auditoría (#47).

Tratamiento por riesgo (#32):

- **bajo**: se ejecuta.
- **medio**: se ejecuta y el resultado se marca con ``revision_sugerida``.
- **alto**: no se ejecuta. Se crea una solicitud en la cola de aprobaciones (#39, #40) y el
  agente recibe su id. Cuando un supervisor la aprueba (``POST /api/approvals/<id>/approve``),
  el gateway ejecuta la invocación original y guarda el resultado; si la rechaza, no se ejecuta
  nada. El agente consulta el estado con ``gobernanza.consultar_solicitud``.

Enmascaramiento (#46, RS-DAT-01): el modelo solo ve tokens (``<RUT_7f3a9c>``) y Odoo recibe los
valores reales, que la bóveda (#45) recupera en el equipo local.

- Los argumentos del agente se normalizan a tokens (si el modelo copió un dato en claro, también
  se tokeniza) y se desenmascaran solo para evaluar la política y ejecutar. Las aprobaciones y la
  traza guardan la versión con tokens. Un token que no está en la bóveda bloquea la invocación.
- El resultado de cada herramienta se enmascara antes de devolverlo al agente.
- ``POST /api/mask`` (solo desde el equipo local) enmascara el mensaje del usuario antes de que
  el agente lo envíe al modelo.
- Sin ``VAULT_KEY`` el gateway no arranca: degradar enviaría datos en claro al modelo o
  rompería las acciones que usan tokens.
"""

import copy
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import jsonschema
import mcp_types as types
from fastapi import FastAPI, HTTPException, Query
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from pydantic import BaseModel, Field, SecretStr
from starlette.requests import Request

from common.config import load_mcp_servers_config
from gateway.approvals import (
    Approval,
    ApprovalError,
    ApprovalNotFound,
    ApprovalQueue,
    InvalidTransition,
)
from gateway.audit import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    AuditEvent,
    AuditFilter,
    AuditLog,
    extract_odoo_refs,
    page_view,
)
from gateway.db import connect
from gateway.downstream import Downstream, DownstreamUnavailable, ToolRoute
from gateway.masking.detectors import SensitiveDataDetector, load_masking_config
from gateway.masking.vault import (
    TOKEN_PATTERN,
    TokenVault,
    UnknownTokenError,
    load_vault_key,
)
from gateway.policy import Decision, PolicyEngine, Risk, load_policies
from gateway.settings import LOCAL_HOSTS, GatewaySettings
from panel.app import mount_panel
from panel.settings import PanelSettings

logger = logging.getLogger(__name__)

# Parámetro opcional que el gateway agrega a cada herramienta: el agente explica por qué la
# invoca. No se reenvía al servidor; queda para la auditoría y las aprobaciones.
JUSTIFICATION = "justificacion"
JUSTIFICATION_SCHEMA = {
    "type": "string",
    "description": "Por qué invocas esta herramienta (queda registrado en la auditoría).",
}

# Marcas que el gateway agrega en "_meta" del resultado.
META_RISK = "gobernanza/riesgo"
META_REVIEW = "gobernanza/revision_sugerida"
META_APPROVAL = "gobernanza/solicitud_id"

# Herramienta propia del gateway: siempre disponible para un agente identificado, riesgo bajo.
QUERY_REQUEST = "gobernanza.consultar_solicitud"
QUERY_REQUEST_TOOL = types.Tool(
    name=QUERY_REQUEST,
    description=(
        "Consulta el estado de una solicitud de aprobación que creaste: pendiente, aprobada, "
        "rechazada (con el comentario del supervisor), expirada, ejecutada (con el resultado) "
        "o fallida (con el error)."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "solicitud_id": {
                "type": "string",
                "description": "Id que devolvió el gateway al dejar la acción pendiente.",
            }
        },
        "required": ["solicitud_id"],
    },
)

# Mensajes al agente: neutros, sin revelar la política interna. Una herramienta inexistente y
# una no permitida reciben el mismo mensaje, para no confirmar qué herramientas existen.
# Bloqueo por política (#42): mismo mensaje para una herramienta no permitida, inexistente o
# con argumentos que la política bloquea. No confirma qué herramientas existen.
NOT_ALLOWED = "La acción no está permitida por la política de la organización."
# La herramienta está permitida, pero su servidor no arrancó o ya no la publica (falla técnica).
NOT_AVAILABLE = "La herramienta {tool} no está disponible."
NO_AGENT = "Falta identificar al agente; la invocación se rechaza."
UNKNOWN_AGENT = "(sin identificar)"
NEEDS_JUSTIFICATION = (
    f"Esta acción requiere una justificación: indica el motivo en el parámetro {JUSTIFICATION}."
)
PENDING_APPROVAL = (
    "Esta acción requiere aprobación de un supervisor y quedó pendiente (solicitud {id}); "
    "todavía no se ejecutó. Consulta su estado con " + QUERY_REQUEST + "."
)
REQUEST_NOT_FOUND = "No existe una solicitud con id {id}."
# El modelo usó un token que no está en la bóveda (lo inventó o lo alteró): no se ejecuta.
INVALID_PROTECTED_DATA = (
    "Los argumentos contienen un dato protegido desconocido; usa los tokens tal como los "
    "entregaron las herramientas."
)
# Contenido que no es texto: no se puede revisar, así que no se entrega al modelo (#46).
NON_TEXT_OMITTED = "[contenido no textual omitido por el gateway]"


def error_result(message: str) -> types.CallToolResult:
    """Resultado de error que ve el agente; nunca incluye detalles internos."""
    return types.CallToolResult(content=[types.TextContent(text=message)], is_error=True)


class Gateway:
    """Lógica del gateway, independiente del transporte HTTP."""

    def __init__(
        self,
        downstream: Downstream,
        policy: PolicyEngine,
        approvals: ApprovalQueue,
        audit_log: AuditLog | None = None,
        vault: TokenVault | None = None,
    ) -> None:
        self.downstream = downstream
        self.policy = policy
        self.approvals = approvals
        # Bóveda de tokens (#46). ``create_app`` siempre la entrega; sin ella (pruebas de otras
        # capas) los argumentos y resultados pasan sin cambios.
        self.vault = vault
        # Sin una traza explícita, se usa la de la misma base que la cola: nunca sin auditar.
        self.audit_log = audit_log or AuditLog(approvals.conn, vault=vault)

    def list_tools(self, agent_id: str | None) -> list[types.Tool]:
        """Herramientas que el agente puede usar: publicadas **y** permitidas por su política,
        más ``gobernanza.consultar_solicitud`` si el agente tiene política."""
        allowed = self.policy.allowed_tools(agent_id) if agent_id else set()
        if not allowed:
            return []
        return [QUERY_REQUEST_TOOL] + [
            self._published_tool(route)
            for name, route in self.downstream.routes.items()
            if name in allowed
        ]

    @staticmethod
    def _published_tool(route: ToolRoute) -> types.Tool:
        schema = copy.deepcopy(route.tool.input_schema)
        schema.setdefault("properties", {})[JUSTIFICATION] = JUSTIFICATION_SCHEMA
        # Sin output_schema: el gateway puede responder con otra forma (por ejemplo, una
        # solicitud pendiente de aprobación) y el cliente MCP rechazaría ese resultado.
        return route.tool.model_copy(
            update={"name": route.qualified_name, "input_schema": schema, "output_schema": None}
        )

    async def handle_call(
        self, agent_id: str | None, tool: str, arguments: dict[str, Any] | None
    ) -> types.CallToolResult:
        """Punto único por el que pasa toda invocación del agente."""
        if not agent_id:
            decision = Decision(False, Risk.ALTO, "invocación sin identificar al agente")
            await self.audit(UNKNOWN_AGENT, tool, "bloqueada", decision, arguments)
            return error_result(NO_AGENT)

        arguments = dict(arguments or {})
        if tool == QUERY_REQUEST:
            if not self.policy.allowed_tools(agent_id):
                decision = Decision(False, Risk.ALTO, f"el agente {agent_id} no tiene política")
                await self.audit(agent_id, tool, "bloqueada", decision, arguments)
                return error_result(NOT_ALLOWED)
            return await self.query_request(agent_id, arguments)
        justification = arguments.pop(JUSTIFICATION, None)
        if justification is not None and not isinstance(justification, str):
            justification = str(justification)

        # #46: la versión con tokens es la que se guarda; la real solo se usa aquí dentro.
        masked_arguments = self.mask(arguments)
        try:
            arguments = self.unmask(masked_arguments)
        except UnknownTokenError:
            decision = Decision(False, Risk.ALTO, "argumentos con un token desconocido")
            await self.audit(agent_id, tool, "bloqueada", decision, masked_arguments)
            return error_result(INVALID_PROTECTED_DATA)

        # La política se evalúa siempre, aunque la herramienta no se haya listado: protege
        # contra invocaciones directas a herramientas no permitidas (RS-POL-01).
        decision = self.policy.evaluate(agent_id, tool, arguments, justification=justification)
        if not decision.allowed:
            await self.audit(agent_id, tool, "bloqueada", decision, masked_arguments)
            message = NEEDS_JUSTIFICATION if decision.missing_justification else NOT_ALLOWED
            return error_result(message)

        route = self.downstream.routes.get(tool)
        if route is None:
            # Permitida por la política, pero su servidor no arrancó o no la publica.
            await self.audit(agent_id, tool, "fallida", decision, masked_arguments)
            return error_result(NOT_AVAILABLE.format(tool=tool))

        try:
            # Validación con el esquema de la herramienta antes de reenviar (RS-VAL-01).
            jsonschema.validate(arguments, route.tool.input_schema)
        except jsonschema.ValidationError as exc:
            await self.audit(agent_id, tool, "bloqueada", decision, masked_arguments)
            # El mensaje de jsonschema puede citar el valor real: vuelve con su token.
            message = self.remask(exc.message, masked_arguments)
            return error_result(f"Argumentos inválidos para {tool}: {message}")

        if decision.risk is Risk.ALTO:
            return await self.request_approval(
                agent_id, route, masked_arguments, self.mask(justification), decision
            )

        try:
            result = await self.downstream.call(route, arguments)
        except DownstreamUnavailable as exc:
            await self.audit(agent_id, tool, "fallida", decision, masked_arguments)
            return error_result(self.remask(str(exc), masked_arguments))

        result = await self.process_result(route, result)
        await self.audit(
            agent_id, tool, "permitida", decision, masked_arguments, odoo_refs=odoo_refs_of(result)
        )
        return self._mark_risk(result, decision.risk)

    @staticmethod
    def _mark_risk(result: types.CallToolResult, risk: Risk) -> types.CallToolResult:
        """Agrega el riesgo en ``_meta``; el riesgo medio queda con revisión sugerida."""
        meta = dict(result.meta or {})
        meta[META_RISK] = str(risk)
        if risk is Risk.MEDIO:
            meta[META_REVIEW] = True
        return result.model_copy(update={"meta": meta})

    # --- Aprobaciones (#40) ------------------------------------------------------------

    async def request_approval(
        self,
        agent_id: str,
        route: ToolRoute,
        arguments: dict[str, Any],
        justification: str | None,
        decision: Decision,
    ) -> types.CallToolResult:
        """Riesgo alto: crea la solicitud sin ejecutar nada y le devuelve su id al agente.

        Los argumentos ya vienen con los datos sensibles como tokens (#46): se guardan así y se
        desenmascaran solo al ejecutar.
        """
        approval = self.approvals.create(
            agent_id=agent_id,
            tool=route.qualified_name,
            args_masked=arguments,
            risk=decision.risk,
            justification=justification,
        )
        await self.audit(
            agent_id, route.qualified_name, "pendiente", decision, arguments, approval=approval
        )
        payload = {
            "estado": "pendiente_aprobacion",
            "solicitud_id": approval.id,
            "mensaje": PENDING_APPROVAL.format(id=approval.id),
        }
        return types.CallToolResult(
            content=[types.TextContent(text=json.dumps(payload, ensure_ascii=False))],
            meta={META_RISK: str(decision.risk), META_APPROVAL: approval.id},
        )

    async def approve(self, approval_id: str, user: str, comment: str | None) -> Approval:
        """Aprueba la solicitud y ejecuta la invocación original; queda ejecutada o fallida.

        La aprobación es atómica (#39): si dos supervisores aprueban a la vez, solo uno ejecuta.
        """
        # El comentario del supervisor puede citar datos y el agente lo lee (#46).
        approval = self.approvals.approve(approval_id, user, self.mask(comment))
        await self._audit_approval(approval, "aprobada")
        route = self.downstream.routes.get(approval.tool)
        if route is None:
            return await self._finish(approval, False, [NOT_AVAILABLE.format(tool=approval.tool)])
        try:
            arguments = await self.prepare_arguments(route, approval.args_masked)
        except UnknownTokenError:
            return await self._finish(approval, False, [INVALID_PROTECTED_DATA])
        try:
            result = await self.downstream.call(route, arguments)
        except DownstreamUnavailable as exc:
            return await self._finish(
                approval, False, [self.remask(str(exc), approval.args_masked)]
            )
        result = await self.process_result(route, result)
        texts = [block.text for block in result.content if isinstance(block, types.TextContent)]
        return await self._finish(approval, not result.is_error, texts, odoo_refs_of(result))

    async def reject(self, approval_id: str, user: str, comment: str | None) -> Approval:
        """Rechaza la solicitud: la acción no se ejecuta."""
        approval = self.approvals.reject(approval_id, user, self.mask(comment))
        await self._audit_approval(approval, "rechazada")
        return approval

    async def _finish(
        self, approval: Approval, ok: bool, texts: list[str], odoo_refs: list[str] | None = None
    ) -> Approval:
        result = {"is_error": not ok, "contenido": texts}
        if ok:
            finished = self.approvals.mark_executed(approval.id, result)
        else:
            finished = self.approvals.mark_failed(approval.id, result)
        await self._audit_approval(finished, finished.status, odoo_refs or [])
        return finished

    async def _audit_approval(
        self, approval: Approval, outcome: str, odoo_refs: list[str] | None = None
    ) -> None:
        """Registra una decisión sobre la solicitud con su aprobador (amenaza PA-06)."""
        reasons = {
            "aprobada": "aprobada por el supervisor",
            "rechazada": "rechazada por el supervisor",
            "ejecutada": "ejecutada tras la aprobación",
            "fallida": "falló al ejecutar tras la aprobación",
        }
        reason = reasons[outcome]
        if outcome in ("aprobada", "rechazada") and approval.decision_comment:
            reason += f": {approval.decision_comment}"
        decision = Decision(allowed=True, risk=approval.risk, reason=reason)
        await self.audit(
            approval.agent_id,
            approval.tool,
            outcome,
            decision,
            approval.args_masked,
            odoo_refs=odoo_refs or [],
            approval=approval,
        )

    async def query_request(self, agent_id: str, arguments: dict[str, Any]) -> types.CallToolResult:
        """``gobernanza.consultar_solicitud``: el agente solo ve sus propias solicitudes."""
        approval_id = str(arguments.get("solicitud_id") or "")
        try:
            approval = self.approvals.get(approval_id)
        except ApprovalNotFound:
            approval = None
        if approval is None or approval.agent_id != agent_id:
            # Mismo mensaje si no existe o es de otro agente: no se confirma su existencia.
            decision = Decision(False, Risk.BAJO, "solicitud inexistente o de otro agente")
            await self.audit(agent_id, QUERY_REQUEST, "bloqueada", decision, arguments)
            return error_result(REQUEST_NOT_FOUND.format(id=approval_id))
        decision = Decision(True, Risk.BAJO, "consulta de una solicitud propia")
        await self.audit(
            agent_id, QUERY_REQUEST, "permitida", decision, arguments, approval=approval
        )
        payload = describe(approval)
        return types.CallToolResult(
            content=[types.TextContent(text=json.dumps(payload, ensure_ascii=False))],
            meta={META_RISK: str(Risk.BAJO)},
        )

    # --- Enmascaramiento (#46) ----------------------------------------------------------

    def mask(self, data: Any) -> Any:
        """Copia de ``data`` con cada dato sensible reemplazado por su token."""
        return self.vault.mask(data) if self.vault is not None and data is not None else data

    def unmask(self, data: Any) -> Any:
        """Copia de ``data`` con los valores reales; ``UnknownTokenError`` ante un token
        que no está en la bóveda."""
        return self.vault.unmask(data) if self.vault is not None else data

    def mask_text(self, text: str) -> str:
        """Enmascara un texto. Si es JSON (como responden los servidores MCP), se enmascara
        la estructura, para reconocer también los campos sensibles (dirección incluida).

        Un texto sin datos sensibles vuelve idéntico (escenario 3 de #17).
        """
        if self.vault is None:
            return text
        try:
            data = json.loads(text)
        except ValueError:
            return self.vault.mask(text)
        if not isinstance(data, dict | list):
            return self.vault.mask(text)
        masked = self.vault.mask(data)
        return text if masked == data else json.dumps(masked, ensure_ascii=False)

    def remask(self, text: str, masked_arguments: Any) -> str:
        """Vuelve a poner los tokens de ``masked_arguments`` en un mensaje que pudo citar sus
        valores reales (un error de validación o del servidor), y enmascara el resto."""
        if self.vault is None:
            return text
        tokens = {match.group() for match in TOKEN_PATTERN.finditer(json.dumps(masked_arguments))}
        for token in sorted(tokens):
            try:
                text = text.replace(self.vault.detokenize(token), token)
            except UnknownTokenError:
                continue
        return self.mask_text(text)

    async def prepare_arguments(
        self, route: ToolRoute, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Reemplaza tokens por valores reales antes de llamar al servidor (#46)."""
        return self.unmask(arguments)

    async def process_result(
        self, route: ToolRoute, result: types.CallToolResult
    ) -> types.CallToolResult:
        """Enmascara los datos sensibles del resultado antes de devolverlo (#46).

        Se enmascara también un resultado de error: puede citar los datos. El contenido que
        no es texto no se puede revisar y se reemplaza por un aviso (falla cerrada).
        """
        if self.vault is None:
            return result
        content: list[Any] = [
            block.model_copy(update={"text": self.mask_text(block.text)})
            if isinstance(block, types.TextContent)
            else types.TextContent(text=NON_TEXT_OMITTED)
            for block in result.content
        ]
        structured = result.structured_content
        if structured is not None:
            structured = self.mask(structured)
        return result.model_copy(update={"content": content, "structured_content": structured})

    async def audit(
        self,
        agent_id: str,
        tool: str,
        outcome: str,
        decision: Decision,
        arguments: dict[str, Any] | None = None,
        *,
        odoo_refs: list[str] | None = None,
        approval: Approval | None = None,
    ) -> None:
        """Registra la decisión en la traza encadenada (#47) y en el log.

        La justificación no se guarda en la traza (es texto libre del agente); la de una
        solicitud de aprobación queda en la cola y se llega a ella por ``approval_id``.
        """
        logger.info(
            "agente=%s herramienta=%s resultado=%s riesgo=%s motivo=%s",
            agent_id,
            tool,
            outcome,
            decision.risk,
            self.mask(decision.reason),  # Un comentario del supervisor puede citar datos
        )
        self.audit_log.append(
            AuditEvent(
                agent_id=agent_id,
                tool=tool,
                decision=outcome,
                risk=decision.risk,
                reason=decision.reason,
                args_masked=self.mask(arguments or {}),
                odoo_refs=odoo_refs or [],
                approver=approval.decided_by if approval else None,
                approval_id=approval.id if approval else None,
            )
        )


def odoo_refs_of(result: types.CallToolResult) -> list[str]:
    """Registros de Odoo que tocó la herramienta (``odoo_refs`` de su respuesta)."""
    if result.structured_content is not None:
        return extract_odoo_refs(result.structured_content)
    for block in result.content:
        if isinstance(block, types.TextContent):
            try:
                return extract_odoo_refs(json.loads(block.text))
            except ValueError:
                return []
    return []


def describe(approval: Approval) -> dict[str, Any]:
    """Vista de una solicitud para el agente y los supervisores (sin datos sin enmascarar)."""
    return {
        "solicitud_id": approval.id,
        "estado": approval.status,
        "agente": approval.agent_id,
        "herramienta": approval.tool,
        "argumentos": approval.args_masked,
        "riesgo": str(approval.risk),
        "justificacion": approval.justification,
        "creada": _iso(approval.created_at),
        "expira": _iso(approval.expires_at),
        "decidida_por": approval.decided_by,
        "decidida_en": _iso(approval.decided_at),
        "comentario": approval.decision_comment,
        "resultado": approval.result,
    }


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


class MaskRequest(BaseModel):
    """Cuerpo de ``POST /api/mask``."""

    text: str = Field(max_length=20_000, description="Texto que se enviará al modelo.")


class ApprovalDecision(BaseModel):
    """Cuerpo de ``POST /api/approvals/<id>/approve`` y ``.../reject``."""

    user: str = Field(min_length=1, description="Quién decide (supervisor).")
    comment: str | None = Field(None, description="Motivo de la decisión.")


def agent_id_from(ctx: ServerRequestContext[Any, Any], header: str) -> str | None:
    """Lee la identificación del agente del encabezado HTTP de la conexión MCP."""
    request = ctx.request
    if isinstance(request, Request):
        return request.headers.get(header) or None
    return None


def create_app(
    settings: GatewaySettings | None = None,
    panel_settings: PanelSettings | None = None,
    *,
    vault_key: SecretStr | None = None,
) -> FastAPI:
    """Crea la aplicación. Falla al iniciar si ``mcp_servers.yaml``, las políticas,
    ``masking.yaml`` o ``users.yaml`` son inválidos, o si falta ``VAULT_KEY`` (``VaultError``).

    ``vault_key`` permite a las pruebas usar su propia clave; por omisión se lee de ``.env``.
    """
    settings = settings or GatewaySettings()
    config = load_mcp_servers_config(settings.mcp_servers_path)
    known_tools = {tool for server in config.servers.values() for tool in server.qualified_tools()}
    policy = load_policies(settings.policies_path, known_tools)
    detector = SensitiveDataDetector(load_masking_config())
    # Falla cerrada (#46): sin clave no hay bóveda y sin bóveda no se arranca.
    vault_key = vault_key or load_vault_key()
    state: dict[str, Gateway] = {}

    async def on_list_tools(
        ctx: ServerRequestContext[Any, Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        agent_id = agent_id_from(ctx, settings.agent_id_header)
        return types.ListToolsResult(tools=state["gateway"].list_tools(agent_id))

    async def on_call_tool(
        ctx: ServerRequestContext[Any, Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        agent_id = agent_id_from(ctx, settings.agent_id_header)
        return await state["gateway"].handle_call(agent_id, params.name, params.arguments)

    mcp_server = Server("gateway", on_list_tools=on_list_tools, on_call_tool=on_call_tool)
    mcp_app = mcp_server.streamable_http_app(streamable_http_path="/mcp", host=settings.host)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        downstream = Downstream(
            config, settings.mcp_servers_path, timeout=settings.downstream_timeout
        )
        conn = connect(settings.db_path)
        approvals = ApprovalQueue(conn, ttl=timedelta(hours=settings.approval_ttl_hours))
        vault = TokenVault(conn, vault_key, detector)
        # La traza guarda los datos sensibles como tokens (RS-AUD-02, #46).
        audit_log = AuditLog(conn, vault=vault)
        try:
            async with downstream, mcp_server.session_manager.run():
                state["gateway"] = Gateway(downstream, policy, approvals, audit_log, vault)
                logger.info("servidores MCP: %s", downstream.status())
                yield
        finally:
            conn.close()

    app = FastAPI(title="Gateway de gobernanza", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, dict[str, str]]:
        """Estado de cada servidor MCP (``ok`` o el motivo por el que no arrancó)."""
        return {"servers": state["gateway"].downstream.status()}

    # API interna de aprobaciones: la usa el CLI de supervisores (#41). Solo escucha en el
    # equipo local y no autentica (riesgo aceptado GW-10); el panel no la usa: decide con el
    # usuario de su sesión y rol supervisor (#51).
    @app.post("/api/approvals/{approval_id}/approve")
    async def approve(approval_id: str, body: ApprovalDecision) -> dict[str, Any]:
        """Aprueba una solicitud pendiente y ejecuta la acción; devuelve su estado final."""
        return await _decide(state["gateway"].approve, approval_id, body)

    @app.post("/api/approvals/{approval_id}/reject")
    async def reject(approval_id: str, body: ApprovalDecision) -> dict[str, Any]:
        """Rechaza una solicitud pendiente; la acción no se ejecuta."""
        return await _decide(state["gateway"].reject, approval_id, body)

    # El agente enmascara aquí el mensaje del usuario antes de enviarlo al modelo (#46). Solo
    # responde a clientes del equipo local: la respuesta crea tokens en la bóveda.
    @app.post("/api/mask")
    async def mask(body: MaskRequest, request: Request) -> dict[str, str]:
        """Devuelve el texto con los datos sensibles reemplazados por tokens."""
        if request.client is None or request.client.host not in LOCAL_HOSTS:
            raise HTTPException(status_code=403, detail="Solo disponible desde el equipo local.")
        return {"text": state["gateway"].mask_text(body.text)}

    # Consulta de la traza para auditores (#48), de solo lectura. Como la API de aprobaciones,
    # solo escucha en el equipo local y no autentica (riesgo aceptado GW-11): la traza no
    # guarda datos sensibles en claro (RS-AUD-02) y nada aquí la modifica.
    @app.get("/api/audit")
    async def audit_entries(
        desde: str | None = Query(None, description="AAAA-MM-DD o fecha y hora ISO (UTC)."),
        hasta: str | None = Query(None, description="Inclusivo; mismo formato que desde."),
        agente: str | None = None,
        herramienta: str | None = None,
        decision: str | None = None,
        limite: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        """Entradas de la traza que cumplen los filtros, de la más reciente a la más antigua."""
        try:
            filters = AuditFilter.from_text(desde, hasta, agente, herramienta, decision)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        page = state["gateway"].audit_log.query(filters, limit=limite, offset=offset)
        return page_view(page)

    # Panel web de supervisores y auditores (#50), con sesión y roles (RS-AUT-01). Resuelve las
    # solicitudes con este mismo gateway y el usuario de la sesión (#51), y consulta y verifica
    # su traza (#52).
    mount_panel(
        app,
        panel_settings,
        approvals=lambda: state["gateway"],
        audit_log=lambda: state["gateway"].audit_log,
    )

    # Las rutas de /mcp se agregan a la aplicación (no se monta en "/" para no tapar /api).
    app.router.routes.extend(mcp_app.routes)
    return app


async def _decide(action: Any, approval_id: str, body: ApprovalDecision) -> dict[str, Any]:
    """Aplica la decisión y traduce los errores de la cola a códigos HTTP."""
    try:
        approval = await action(approval_id, body.user, body.comment)
    except ApprovalNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except InvalidTransition as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ApprovalError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return describe(approval)
