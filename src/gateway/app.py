"""Aplicación del gateway: servidor MCP agregador en ``/mcp`` (Streamable HTTP).

El agente se conecta solo aquí (RS-GW-01). Cada agente ve únicamente las herramientas que su
política le permite, y toda invocación pasa por ``Gateway.handle_call``, el punto único donde se
aplican las políticas (#31, #32) y se conectan las aprobaciones (#40), el enmascaramiento (#46)
y la auditoría (#47).

Tratamiento por riesgo (#32):

- **bajo**: se ejecuta.
- **medio**: se ejecuta y el resultado se marca con ``revision_sugerida``.
- **alto**: se deriva al flujo de aprobación (``request_approval``). Hasta que exista #40, se
  bloquea con el mensaje "requiere aprobación".
"""

import copy
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import jsonschema
import mcp_types as types
from fastapi import FastAPI
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from starlette.requests import Request

from common.config import load_mcp_servers_config
from gateway.downstream import Downstream, DownstreamUnavailable, ToolRoute
from gateway.policy import Decision, PolicyEngine, Risk, load_policies
from gateway.settings import GatewaySettings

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

# Mensajes al agente: neutros, sin revelar la política interna. Una herramienta inexistente y
# una no permitida reciben el mismo mensaje, para no confirmar qué herramientas existen.
NOT_AVAILABLE = "La herramienta {tool} no está disponible."
NO_AGENT = "Falta identificar al agente; la invocación se rechaza."
NEEDS_JUSTIFICATION = (
    f"Esta acción requiere una justificación: indica el motivo en el parámetro {JUSTIFICATION}."
)
NEEDS_APPROVAL = "Esta acción requiere aprobación de un supervisor; no se ejecutó."


def error_result(message: str) -> types.CallToolResult:
    """Resultado de error que ve el agente; nunca incluye detalles internos."""
    return types.CallToolResult(content=[types.TextContent(text=message)], is_error=True)


class Gateway:
    """Lógica del gateway, independiente del transporte HTTP."""

    def __init__(self, downstream: Downstream, policy: PolicyEngine) -> None:
        self.downstream = downstream
        self.policy = policy

    def list_tools(self, agent_id: str | None) -> list[types.Tool]:
        """Herramientas que el agente puede usar: publicadas **y** permitidas por su política."""
        if not agent_id:
            return []
        allowed = self.policy.allowed_tools(agent_id)
        return [
            self._published_tool(route)
            for name, route in self.downstream.routes.items()
            if name in allowed
        ]

    @staticmethod
    def _published_tool(route: ToolRoute) -> types.Tool:
        schema = copy.deepcopy(route.tool.input_schema)
        schema.setdefault("properties", {})[JUSTIFICATION] = JUSTIFICATION_SCHEMA
        return route.tool.model_copy(update={"name": route.qualified_name, "input_schema": schema})

    async def handle_call(
        self, agent_id: str | None, tool: str, arguments: dict[str, Any] | None
    ) -> types.CallToolResult:
        """Punto único por el que pasa toda invocación del agente."""
        if not agent_id:
            return error_result(NO_AGENT)

        arguments = dict(arguments or {})
        justification = arguments.pop(JUSTIFICATION, None)
        if justification is not None and not isinstance(justification, str):
            justification = str(justification)

        # La política se evalúa siempre, aunque la herramienta no se haya listado: protege
        # contra invocaciones directas a herramientas no permitidas (RS-POL-01).
        decision = self.policy.evaluate(agent_id, tool, arguments, justification=justification)
        if not decision.allowed:
            await self.audit(agent_id, tool, justification, "bloqueada", decision)
            message = (
                NEEDS_JUSTIFICATION
                if decision.missing_justification
                else NOT_AVAILABLE.format(tool=tool)
            )
            return error_result(message)

        route = self.downstream.routes.get(tool)
        if route is None:
            # Permitida por la política, pero su servidor no arrancó o no la publica.
            await self.audit(agent_id, tool, justification, "fallida", decision)
            return error_result(NOT_AVAILABLE.format(tool=tool))

        try:
            # Validación con el esquema de la herramienta antes de reenviar (RS-VAL-01).
            jsonschema.validate(arguments, route.tool.input_schema)
        except jsonschema.ValidationError as exc:
            await self.audit(agent_id, tool, justification, "bloqueada", decision)
            return error_result(f"Argumentos inválidos para {tool}: {exc.message}")

        if decision.risk is Risk.ALTO:
            return await self.request_approval(agent_id, route, arguments, justification, decision)

        arguments = await self.prepare_arguments(route, arguments)
        try:
            result = await self.downstream.call(route, arguments)
        except DownstreamUnavailable as exc:
            await self.audit(agent_id, tool, justification, "fallida", decision)
            return error_result(str(exc))

        result = await self.process_result(route, result)
        await self.audit(agent_id, tool, justification, "permitida", decision)
        return self._mark_risk(result, decision.risk)

    @staticmethod
    def _mark_risk(result: types.CallToolResult, risk: Risk) -> types.CallToolResult:
        """Agrega el riesgo en ``_meta``; el riesgo medio queda con revisión sugerida."""
        meta = dict(result.meta or {})
        meta[META_RISK] = str(risk)
        if risk is Risk.MEDIO:
            meta[META_REVIEW] = True
        return result.model_copy(update={"meta": meta})

    # --- Ganchos: se implementan en tareas posteriores ---------------------------------

    async def request_approval(
        self,
        agent_id: str,
        route: ToolRoute,
        arguments: dict[str, Any],
        justification: str | None,
        decision: Decision,
    ) -> types.CallToolResult:
        """Flujo de aprobación para riesgo alto (#40). Por ahora bloquea sin ejecutar."""
        await self.audit(agent_id, route.qualified_name, justification, "bloqueada", decision)
        return error_result(NEEDS_APPROVAL)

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
        justification: str | None,
        outcome: str,
        decision: Decision,
    ) -> None:
        """Registra la decisión en la traza encadenada (#47); por ahora, en el log."""
        logger.info(
            "agente=%s herramienta=%s resultado=%s riesgo=%s motivo=%s",
            agent_id,
            tool,
            outcome,
            decision.risk,
            decision.reason,
        )


def agent_id_from(ctx: ServerRequestContext[Any, Any], header: str) -> str | None:
    """Lee la identificación del agente del encabezado HTTP de la conexión MCP."""
    request = ctx.request
    if isinstance(request, Request):
        return request.headers.get(header) or None
    return None


def create_app(settings: GatewaySettings | None = None) -> FastAPI:
    """Crea la aplicación. Falla al iniciar si ``mcp_servers.yaml`` o las políticas son
    inválidos."""
    settings = settings or GatewaySettings()
    config = load_mcp_servers_config(settings.mcp_servers_path)
    known_tools = {tool for server in config.servers.values() for tool in server.qualified_tools()}
    policy = load_policies(settings.policies_path, known_tools)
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
        async with downstream, mcp_server.session_manager.run():
            state["gateway"] = Gateway(downstream, policy)
            logger.info("servidores MCP: %s", downstream.status())
            yield

    app = FastAPI(title="Gateway de gobernanza", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, dict[str, str]]:
        """Estado de cada servidor MCP (``ok`` o el motivo por el que no arrancó)."""
        return {"servers": state["gateway"].downstream.status()}

    # Las rutas de /mcp se agregan a la aplicación (no se monta en "/" para no tapar /api).
    app.router.routes.extend(mcp_app.routes)
    return app
