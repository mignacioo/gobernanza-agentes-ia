"""Consola del agente: ``uv run python -m agent --agent-id agente-comercial``.

Requiere el gateway en ejecución (``uv run python -m gateway``). Comandos: ``/herramientas``
lista lo que el gateway expone a este agente; ``/salir`` (o Ctrl+D) termina.
"""

import argparse
import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable

from agent.core import Agent, AgentReply
from agent.gateway_client import GatewayClient, GatewayUnavailable
from agent.providers import LLMError, create_provider
from agent.settings import AgentSettings

PROMPT = "tú> "
EXIT_COMMANDS = {"/salir", "salir", "exit", "quit"}

Input = Callable[[str], Awaitable[str]]
Output = Callable[[str], None]


def first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else ""


def format_reply(reply: AgentReply) -> str:
    """Muestra las herramientas usadas en el turno y la respuesta."""
    lines = []
    for execution in reply.executions:
        risk = execution.outcome.risk
        status = "bloqueada o con error" if execution.outcome.is_error else f"riesgo {risk}"
        if execution.outcome.meta.get("gobernanza/revision_sugerida"):
            status += ", revisión sugerida"
        lines.append(f"  → {execution.call.name} ({status})")
    prefix = "error> " if reply.is_error else "agente> "
    lines.append(prefix + reply.text)
    return "\n".join(lines)


async def run_console(agent: Agent, read: Input, write: Output) -> None:
    """Bucle de lectura: separado de ``main`` para poder probarlo sin consola."""
    write("Escribe tu consulta. /herramientas para ver las disponibles, /salir para terminar.")
    while True:
        try:
            text = (await read(PROMPT)).strip()
        except EOFError:
            break
        if not text:
            continue
        if text.lower() in EXIT_COMMANDS:
            break
        if text.lower() == "/herramientas":
            try:
                tools = await agent.gateway.list_tools()
            except GatewayUnavailable as exc:
                write(f"error> {exc}")
                continue
            write(
                "\n".join(f"  {t.name}: {first_line(t.description)}" for t in tools)
                or "  (el gateway no expone herramientas a este agente)"
            )
            continue
        write(format_reply(await agent.ask(text)))


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agent", description=__doc__)
    parser.add_argument("--agent-id", required=True, help="Identificación ante el gateway.")
    parser.add_argument("--gateway-url", help="URL del endpoint /mcp del gateway.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING)
    settings = AgentSettings()
    url = args.gateway_url or settings.gateway_url
    try:
        provider = create_provider(settings.llm_provider)
        prompt = settings.prompt_path.read_text(encoding="utf-8")
        async with GatewayClient(
            url, args.agent_id, header=settings.agent_id_header, timeout=settings.gateway_timeout
        ) as gateway:
            agent = Agent(provider, gateway, prompt, settings.max_tool_iterations)
            print(f"Conectado al gateway {url} como {args.agent_id}.")
            await run_console(agent, lambda p: asyncio.to_thread(input, p), print)
    except (LLMError, GatewayUnavailable, OSError) as exc:
        print(f"error> {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
