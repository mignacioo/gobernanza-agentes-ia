"""Aplicación del gateway: servidor MCP agregador en ``/mcp`` (Streamable HTTP).

El agente se conecta solo aquí (RS-GW-01). El gateway lista las herramientas de todos los
servidores propios con su prefijo y toda invocación pasa por ``Gateway.handle_call``, el punto
único donde se conectan las políticas (#31, #32), las aprobaciones (#40), el enmascaramiento
(#46) y la auditoría (#47). Por ahora esos ganchos están vacíos y dejan pasar la invocación.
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
from gateway.settings import GatewaySettings

logger = logging.getLogger(__name__)

# Parámetro opcional que el gateway agrega a cada herramienta: el agente explica por qué la
# invoca. No se reenvía al servidor; queda para la auditoría y las aprobaciones.
JUSTIFICATION = "justificacion"
JUSTIFICATION_SCHEMA = {
    "type": "string",
    "description": "Por qué invocas esta herramienta (queda registrado en la auditoría).",
}


def error_result(message: str) -> types.CallToolResult:
    """Resultado de error que ve el agente; nunca incluye detalles internos."""
    return types.CallToolResult(content=[types.TextContent(text=message)], is_error=True)


class Gateway:
    """Lógica del gateway, independiente del transporte HTTP."""

    def __init__(self, downstream: Downstream) -> None:
        self.downstream = downstream

    def list_tools(self) -> list[types.Tool]:
        """Herramientas publicadas: nombre con prefijo y ``justificacion`` en el esquema."""
        return [self._published_tool(route) for route in self.downstream.routes.values()]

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
            return error_result("Falta identificar al agente; la invocación se rechaza.")
        route = self.downstream.routes.get(tool)
        if route is None:
            # Denegación por defecto: lo que no está publicado no se ejecuta (RS-POL-01).
            await self.audit(agent_id, tool, None, "bloqueada", "herramienta no disponible")
            return error_result(f"La herramienta {tool} no está disponible.")

        arguments = dict(arguments or {})
        justification = arguments.pop(JUSTIFICATION, None)
        try:
            # Validación con el esquema de la herramienta antes de reenviar (RS-VAL-01).
            jsonschema.validate(arguments, route.tool.input_schema)
        except jsonschema.ValidationError as exc:
            await self.audit(agent_id, tool, justification, "bloqueada", "argumentos inválidos")
            return error_result(f"Argumentos inválidos para {tool}: {exc.message}")

        blocked = await self.check_policy(agent_id, route, arguments)
        if blocked is not None:
            await self.audit(agent_id, tool, justification, "bloqueada", blocked)
            return error_result(blocked)

        arguments = await self.prepare_arguments(route, arguments)
        try:
            result = await self.downstream.call(route, arguments)
        except DownstreamUnavailable as exc:
            await self.audit(agent_id, tool, justification, "fallida", str(exc))
            return error_result(str(exc))

        result = await self.process_result(route, result)
        await self.audit(agent_id, tool, justification, "permitida", None)
        return result

    # --- Ganchos: se implementan en tareas posteriores ---------------------------------

    async def check_policy(
        self, agent_id: str, route: ToolRoute, arguments: dict[str, Any]
    ) -> str | None:
        """Motor de políticas (#31, #32). Devuelve el motivo del bloqueo o ``None``."""
        return None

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
        decision: str,
        detail: str | None,
    ) -> None:
        """Registra la decisión en la traza encadenada (#47)."""
        logger.info(
            "agente=%s herramienta=%s decision=%s %s", agent_id, tool, decision, detail or ""
        )


def agent_id_from(ctx: ServerRequestContext[Any, Any], header: str) -> str | None:
    """Lee la identificación del agente del encabezado HTTP de la conexión MCP."""
    request = ctx.request
    if isinstance(request, Request):
        return request.headers.get(header) or None
    return None


def create_app(settings: GatewaySettings | None = None) -> FastAPI:
    """Crea la aplicación. Falla al iniciar si ``mcp_servers.yaml`` es inválido."""
    settings = settings or GatewaySettings()
    config = load_mcp_servers_config(settings.mcp_servers_path)
    state: dict[str, Gateway] = {}

    async def on_list_tools(
        ctx: ServerRequestContext[Any, Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=state["gateway"].list_tools())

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
            state["gateway"] = Gateway(downstream)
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
