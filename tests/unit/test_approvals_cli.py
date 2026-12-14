"""Pruebas del CLI de aprobación para supervisores (#41).

La mayoría usa una base temporal y un gateway falso (``httpx.MockTransport``). La última levanta
el gateway real con servidores de ejemplo y aprueba por el CLI, sin Odoo.
"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from gateway.approvals import ApprovalQueue
from gateway.approvals_cli import format_table, gateway_url, main
from gateway.db import connect
from gateway.policy import Risk
from gateway.settings import GatewaySettings
from gateway_support import TWO_SERVERS, mcp_client, running_gateway, text

ARGS = {"factura_id": 20}
JUSTIFICATION = "El cliente pidió la factura."


@pytest.fixture
def settings(tmp_path: Path) -> GatewaySettings:
    return GatewaySettings(db_path=tmp_path / "gateway.db")


@pytest.fixture
def queue(settings: GatewaySettings) -> ApprovalQueue:
    return ApprovalQueue(connect(settings.db_path))


def new_request(queue: ApprovalQueue, **overrides) -> str:
    values = {
        "agent_id": "agente-comercial",
        "tool": "facturacion.validar_factura",
        "args_masked": ARGS,
        "risk": Risk.ALTO,
        "justification": JUSTIFICATION,
    }
    return queue.create(**(values | overrides)).id


class FakeGateway:
    """Gateway falso: registra las peticiones y responde lo indicado."""

    def __init__(self, status: int = 200, body: dict | None = None, down: bool = False) -> None:
        self.requests: list[httpx.Request] = []
        self.status = status
        self.body = body or {"estado": "ejecutada", "resultado": {"contenido": ['{"numero": 9}']}}
        self.down = down

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("conexión rechazada", request=request)
        return httpx.Response(self.status, json=self.body)

    def client(self) -> httpx.Client:
        return httpx.Client(
            base_url="http://127.0.0.1:8080", transport=httpx.MockTransport(self.handler)
        )


def run(settings: GatewaySettings, argv: list[str], answer: str = "", gateway=None):
    """Ejecuta el CLI y devuelve (código de salida, salida, preguntas hechas)."""
    output: list[str] = []
    questions: list[str] = []

    def read(prompt: str) -> str:
        questions.append(prompt)
        return answer

    client = gateway.client() if gateway else None
    code = main(argv, settings=settings, read=read, write=output.append, client=client)
    return code, "\n".join(output), questions


# --- list y show -------------------------------------------------------------------------


def test_list_without_requests(settings: GatewaySettings) -> None:
    """Escenario 3 de #15: sin pendientes, el supervisor ve que no hay solicitudes."""
    assert run(settings, ["list"])[:2] == (0, "No hay solicitudes pendientes.")
    assert run(settings, ["list", "--estado", "todas"])[:2] == (0, "No hay solicitudes.")


def test_list_shows_pending_with_context(settings: GatewaySettings, queue: ApprovalQueue) -> None:
    pending = new_request(queue)
    rejected = new_request(queue)
    queue.reject(rejected, "supervisora")

    code, output, _ = run(settings, ["list"])
    assert code == 0
    header, row = output.splitlines()
    assert header.split()[:6] == ["ID", "CREADA", "AGENTE", "HERRAMIENTA", "RIESGO", "ESTADO"]
    assert row.startswith(pending[:8])
    for value in ("agente-comercial", "facturacion.validar_factura", "alto", "pendiente"):
        assert value in row
    assert JUSTIFICATION in row and '{"factura_id": 20}' in row

    code, output, _ = run(settings, ["list", "--estado", "todas"])
    assert len(output.splitlines()) == 3


def test_table_truncates_long_values(queue: ApprovalQueue) -> None:
    approval = queue.get(new_request(queue, justification="x" * 100))
    row = format_table([approval]).splitlines()[1]
    assert "x" * 39 + "…" in row and "x" * 41 not in row


def test_show_gives_full_context(settings: GatewaySettings, queue: ApprovalQueue) -> None:
    """Criterio de #41: el supervisor ve el contexto completo antes de decidir."""
    approval_id = new_request(queue)
    code, output, _ = run(settings, ["show", approval_id[:6]])  # basta un prefijo
    assert code == 0
    for line in (
        f"Solicitud      {approval_id}",
        "Estado         pendiente",
        "Agente         agente-comercial",
        "Herramienta    facturacion.validar_factura",
        "Riesgo         alto",
        f"Justificación  {JUSTIFICATION}",
        '  "factura_id": 20',
    ):
        assert line in output


def test_show_decided_request_with_result(settings: GatewaySettings, queue: ApprovalQueue) -> None:
    approval_id = new_request(queue)
    queue.approve(approval_id, "supervisora", "Revisado.")
    queue.mark_executed(approval_id, {"is_error": False, "contenido": ['{"numero": "FAC 9"}']})
    output = run(settings, ["show", approval_id])[1]
    assert "Decidida por   supervisora" in output
    assert "Comentario     Revisado." in output
    assert '"numero": "FAC 9"' in output


@pytest.mark.parametrize(
    ("approval_id", "message"),
    [("zzz", "No existe una solicitud con id zzz."), ("", "No existe una solicitud con id .")],
)
def test_show_unknown(settings: GatewaySettings, approval_id: str, message: str) -> None:
    assert run(settings, ["show", approval_id])[:2] == (1, f"error: {message}")


def test_ambiguous_prefix(settings: GatewaySettings, queue: ApprovalQueue) -> None:
    ids = [new_request(queue) for _ in range(40)]  # con 40 ids, algún primer carácter se repite
    first = [i[0] for i in ids]
    prefix = next(c for c in first if first.count(c) > 1)
    code, output, _ = run(settings, ["show", prefix])
    assert (code, output) == (1, f"error: El id {prefix} es ambiguo: escribe más caracteres.")


# --- approve y reject --------------------------------------------------------------------


def test_approve_shows_context_asks_and_calls_gateway(
    settings: GatewaySettings, queue: ApprovalQueue
) -> None:
    approval_id = new_request(queue)
    gateway = FakeGateway()
    argv = ["approve", approval_id[:8], "--user", "supervisora", "--comment", "OK"]
    code, output, questions = run(settings, argv, answer="s", gateway=gateway)

    assert code == 0
    assert questions == ["¿Aprobar y ejecutar esta acción? [s/N] "]
    assert output.index(JUSTIFICATION) < output.index("Solicitud ejecutada.")
    assert '"numero": 9' in output
    [request] = gateway.requests
    assert request.url.path == f"/api/approvals/{approval_id}/approve"  # id completo
    assert json.loads(request.content) == {"user": "supervisora", "comment": "OK"}


def test_reject_calls_gateway(settings: GatewaySettings, queue: ApprovalQueue) -> None:
    approval_id = new_request(queue)
    gateway = FakeGateway(body={"estado": "rechazada", "resultado": None})
    argv = ["reject", approval_id, "--user", "supervisora", "--yes"]
    code, output, questions = run(settings, argv, gateway=gateway)
    assert (code, questions) == (0, [])
    assert output.endswith("Solicitud rechazada.")
    assert gateway.requests[0].url.path.endswith("/reject")


@pytest.mark.parametrize("answer", ["", "n", "no"])
def test_cancel_does_not_call_gateway(
    settings: GatewaySettings, queue: ApprovalQueue, answer: str
) -> None:
    gateway = FakeGateway()
    argv = ["approve", new_request(queue), "--user", "supervisora"]
    code, output, _ = run(settings, argv, answer=answer, gateway=gateway)
    assert (code, gateway.requests) == (0, [])
    assert output.endswith("Cancelado: no se cambió nada.")


def test_failed_execution_returns_error_code(
    settings: GatewaySettings, queue: ApprovalQueue
) -> None:
    gateway = FakeGateway(
        body={"estado": "fallida", "resultado": {"contenido": ["Odoo no pudo validar."]}}
    )
    argv = ["approve", new_request(queue), "--user", "supervisora", "--yes"]
    code, output, _ = run(settings, argv, gateway=gateway)
    assert code == 1
    assert output.endswith("Solicitud fallida.\nOdoo no pudo validar.")


def test_cannot_decide_non_pending(settings: GatewaySettings, queue: ApprovalQueue) -> None:
    approval_id = new_request(queue)
    queue.reject(approval_id, "supervisora")
    gateway = FakeGateway()
    argv = ["approve", approval_id, "--user", "otra", "--yes"]
    code, output, _ = run(settings, argv, gateway=gateway)
    assert code == 1
    assert output.endswith("error: La solicitud está rechazada; no se puede aprobar.")
    assert gateway.requests == []


def test_gateway_down(settings: GatewaySettings, queue: ApprovalQueue) -> None:
    approval_id = new_request(queue)
    argv = ["approve", approval_id, "--user", "supervisora", "--yes"]
    code, output, _ = run(settings, argv, gateway=FakeGateway(down=True))
    assert code == 1
    assert "El gateway no responde en http://127.0.0.1:8080" in output
    assert queue.get(approval_id).status == "pendiente"


def test_gateway_error_detail_is_shown(settings: GatewaySettings, queue: ApprovalQueue) -> None:
    gateway = FakeGateway(status=409, body={"detail": "La solicitud x está aprobada."})
    argv = ["approve", new_request(queue), "--user", "supervisora", "--yes"]
    assert run(settings, argv, gateway=gateway)[1].endswith("error: La solicitud x está aprobada.")


def test_user_is_required(settings: GatewaySettings) -> None:
    with pytest.raises(SystemExit):
        main(["approve", "abc"], settings=settings)


@pytest.mark.parametrize(
    ("host", "url"), [("127.0.0.1", "http://127.0.0.1:8080"), ("::1", "http://[::1]:8080")]
)
def test_gateway_url(host: str, url: str) -> None:
    assert gateway_url(GatewaySettings(host=host)) == url


# --- Con el gateway real -----------------------------------------------------------------

POLICIES = """
default: deny
agents:
  agente-comercial:
    tools:
      uno.eco:
        risk: bajo
        escalate_if: {field: texto, eq: "validar", to: alto}
"""


async def test_cli_approves_through_running_gateway(tmp_path: Path) -> None:
    """La aprobación desde el CLI pasa por el gateway, que ejecuta la acción original."""
    settings = GatewaySettings(db_path=tmp_path / "gateway.db")
    with running_gateway(tmp_path, TWO_SERVERS, POLICIES) as url:
        async with mcp_client(url, "agente-comercial") as client:
            pending = json.loads(text(await client.call_tool("uno.eco", {"texto": "validar"})))
        output: list[str] = []
        argv = ["--gateway-url", url, "approve", pending["solicitud_id"], "--user", "sup", "--yes"]
        code = await asyncio.to_thread(main, argv, settings=settings, write=output.append)

    assert code == 0
    assert output[-2:] == ["Solicitud ejecutada.", "validar"]
