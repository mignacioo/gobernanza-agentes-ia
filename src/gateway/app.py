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
from pydantic import BaseModel, Field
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
from gateway.policy import Decision, PolicyEngine, Risk, load_policies
from gateway.settings import GatewaySettings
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
    ) -> None:
        self.downstream = downstream
        self.policy = policy
        self.approvals = approvals
        # Sin una traza explícita, se usa la de la misma base que la cola: nunca sin auditar.
        self.audit_log = audit_log or AuditLog(approvals.conn)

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

        # La política se evalúa siempre, aunque la herramienta no se haya listado: protege
        # contra invocaciones directas a herramientas no permitidas (RS-POL-01).
        decision = self.policy.evaluate(agent_id, tool, arguments, justification=justification)
        if not decision.allowed:
            await self.audit(agent_id, tool, "bloqueada", decision, arguments)
            message = NEEDS_JUSTIFICATION if decision.missing_justification else NOT_ALLOWED
            return error_result(message)

        route = self.downstream.routes.get(tool)
        if route is None:
            # Permitida por la política, pero su servidor no arrancó o no la publica.
            await self.audit(agent_id, tool, "fallida", decision, arguments)
            return error_result(NOT_AVAILABLE.format(tool=tool))

        try:
            # Validación con el esquema de la herramienta antes de reenviar (RS-VAL-01).
            jsonschema.validate(arguments, route.tool.input_schema)
        except jsonschema.ValidationError as exc:
            await self.audit(agent_id, tool, "bloqueada", decision, arguments)
            return error_result(f"Argumentos inválidos para {tool}: {exc.message}")

        if decision.risk is Risk.ALTO:
            return await self.request_approval(agent_id, route, arguments, justification, decision)

        masked_arguments = arguments
        arguments = await self.prepare_arguments(route, arguments)
        try:
            result = await self.downstream.call(route, arguments)
        except DownstreamUnavailable as exc:
            await self.audit(agent_id, tool, "fallida", decision, masked_arguments)
            return error_result(str(exc))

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
        approval = self.approvals.approve(approval_id, user, comment)
        await self._audit_approval(approval, "aprobada")
        route = self.downstream.routes.get(approval.tool)
        if route is None:
            return await self._finish(approval, False, [NOT_AVAILABLE.format(tool=approval.tool)])
        arguments = await self.prepare_arguments(route, approval.args_masked)
        try:
            result = await self.downstream.call(route, arguments)
        except DownstreamUnavailable as exc:
            return await self._finish(approval, False, [str(exc)])
        result = await self.process_result(route, result)
        texts = [block.text for block in result.content if isinstance(block, types.TextContent)]
        return await self._finish(approval, not result.is_error, texts, odoo_refs_of(result))

    async def reject(self, approval_id: str, user: str, comment: str | None) -> Approval:
        """Rechaza la solicitud: la acción no se ejecuta."""
        approval = self.approvals.reject(approval_id, user, comment)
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

    # --- Ganchos: se implementan en tareas posteriores ---------------------------------

    async def prepare_arguments(
        self, route: ToolRoute, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Reemplaza tokens por valores reales antes de llamar al servidor (#46)."""
        return arguments

    async def process_result(
        self, route: ToolRoute, result: types.CallToolResult
    ) -> types.CallToolResult:
        """Enmascara los datos sensibles del resultado antes de devolverlo (#46)."""
        return result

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
            decision.reason,
        )
        self.audit_log.append(
            AuditEvent(
                agent_id=agent_id,
                tool=tool,
                decision=outcome,
                risk=decision.risk,
                reason=decision.reason,
                args_masked=arguments or {},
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
    settings: GatewaySettings | None = None, panel_settings: PanelSettings | None = None
) -> FastAPI:
    """Crea la aplicación. Falla al iniciar si ``mcp_servers.yaml``, las políticas,
    ``masking.yaml`` o ``users.yaml`` son inválidos."""
    settings = settings or GatewaySettings()
    config = load_mcp_servers_config(settings.mcp_servers_path)
    known_tools = {tool for server in config.servers.values() for tool in server.qualified_tools()}
    policy = load_policies(settings.policies_path, known_tools)
    # La traza pasa los argumentos por el detector de datos sensibles (RS-AUD-02).
    detector = SensitiveDataDetector(load_masking_config())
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
        audit_log = AuditLog(conn, detector)
        try:
            async with downstream, mcp_server.session_manager.run():
                state["gateway"] = Gateway(downstream, policy, approvals, audit_log)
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
    # solicitudes con este mismo gateway y el usuario de la sesión (#51).
    mount_panel(app, panel_settings, approvals=lambda: state["gateway"])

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
