"""Pruebas de la vista de solicitudes del panel (#51): lista, detalle, evaluación y decisión.

Usan el ``Gateway`` real (la misma lógica de aprobación que el CLI, #41) con un servidor
downstream falso que registra las llamadas, una cola SQLite temporal y un reloj fijo. Solo
datos ficticios; usuarios y claves se generan aquí (4 rondas de bcrypt, para ir rápido).
"""

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import mcp_types as types
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from gateway.app import Gateway, create_app
from gateway.approvals import EXECUTED, PENDING, REJECTED, ApprovalQueue
from gateway.db import connect
from gateway.decision_log import DecisionLog
from gateway.policy import Risk
from gateway.settings import GatewaySettings
from gateway_support import TWO_SERVERS, write
from panel.app import create_panel
from panel.routes_approvals import odoo_links, remaining
from panel.settings import PanelSettings
from panel.users import Role, hash_password, save_user

SECRET = "clave-de-prueba-del-panel-0123456789abcdef"  # noqa: S105 (ficticia)
PASSWORDS = {
    "ana.supervisora": "supervisora-de-prueba-1",
    "luis.supervisor": "supervisor-de-prueba-2",
    "pedro.auditor": "auditor-de-prueba-123",
    # Un supervisor con el mismo nombre que el agente: no puede resolver sus solicitudes.
    "agente-comercial": "agente-supervisor-1234",
}
ROLES = {
    "ana.supervisora": Role.SUPERVISOR,
    "luis.supervisor": Role.SUPERVISOR,
    "pedro.auditor": Role.AUDITOR,
    "agente-comercial": Role.SUPERVISOR,
}
ODOO_URL = "http://odoo.test:8069"
TOOL = "facturacion.validar_factura"
START = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
JUSTIFICATION_TEXT = "El cliente envió la orden de compra OC-123."


class FakeDownstream:
    """Servidor MCP falso: registra cada llamada y responde como ``validar_factura``."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.routes = {TOOL: SimpleNamespace(qualified_name=TOOL)}

    async def call(self, route: Any, arguments: dict[str, Any]) -> types.CallToolResult:
        self.calls.append(arguments)
        text = json.dumps({"numero": "FAC/2026/00042", "odoo_refs": ["account.move:13"]})
        return types.CallToolResult(content=[types.TextContent(text=text)])


@pytest.fixture(scope="module")
def users_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("panel") / "users.yaml"
    for username, password in PASSWORDS.items():
        save_user(path, username, hash_password(password, rounds=4), ROLES[username])
    return path


@pytest.fixture
def settings(users_file: Path) -> PanelSettings:
    return PanelSettings(
        secret_key=SecretStr(SECRET), users_path=users_file, odoo_url=ODOO_URL, _env_file=None
    )


@pytest.fixture
def downstream() -> FakeDownstream:
    return FakeDownstream()


@pytest.fixture
def gateway(tmp_path: Path, downstream: FakeDownstream) -> Gateway:
    queue = ApprovalQueue(connect(tmp_path / "gateway.db"), clock=lambda: START)
    decisions = DecisionLog(tmp_path / "gateway_decisions.jsonl")
    return Gateway(downstream, policy=None, approvals=queue, decisions=decisions)


@pytest.fixture
def app(settings: PanelSettings, gateway: Gateway) -> FastAPI:
    app = FastAPI()
    app.mount("/panel", create_panel(settings, approvals=lambda: gateway))
    return app


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app, follow_redirects=False)


def new_request(gateway: Gateway, **overrides: Any) -> str:
    values = {
        "agent_id": "agente-comercial",
        "tool": TOOL,
        "args_masked": {"factura_id": 13, "monto_total": 119000.0, "cliente": "[CLIENTE_1]"},
        "risk": Risk.ALTO,
        "justification": JUSTIFICATION_TEXT,
    }
    return gateway.approvals.create(**(values | overrides)).id


def csrf_from(client: TestClient, url: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', client.get(url).text)
    assert match, f"{url} no trae token CSRF"
    return match.group(1)


def login(client: TestClient, username: str) -> None:
    token = csrf_from(client, "/panel/login")
    data = {"username": username, "password": PASSWORDS[username], "csrf_token": token}
    assert client.post("/panel/login", data=data).status_code == 303


def detail_url(approval_id: str) -> str:
    return f"/panel/aprobaciones/{approval_id}"


def evaluate(client: TestClient, approval_id: str, evaluation: str = "de_acuerdo"):
    token = csrf_from(client, detail_url(approval_id))
    data = {"evaluacion": evaluation, "csrf_token": token}
    return client.post(f"{detail_url(approval_id)}/evaluar", data=data)


def resolve(client: TestClient, approval_id: str, decision: str, comment: str = ""):
    token = csrf_from(client, detail_url(approval_id))
    data = {"decision": decision, "comentario": comment, "csrf_token": token}
    return client.post(f"{detail_url(approval_id)}/resolver", data=data)


def audit_lines(caplog: pytest.LogCaptureFixture, event: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "panel.auditoria" and f"evento={event}" in r.getMessage()
    ]


# --- Lista de pendientes ----------------------------------------------------------------


def test_sin_pendientes_lo_indica(client: TestClient) -> None:
    """HU04, escenario 3: sin acciones pendientes, el supervisor ve que no hay solicitudes."""
    login(client, "ana.supervisora")
    response = client.get("/panel/aprobaciones")
    assert response.status_code == 200
    assert "No hay solicitudes pendientes." in response.text


def test_lista_muestra_pendientes_con_tiempo_restante(client: TestClient, gateway: Gateway) -> None:
    approval_id = new_request(gateway)
    decided = new_request(gateway)
    gateway.approvals.reject(decided, "luis.supervisor", "No corresponde.")
    login(client, "ana.supervisora")
    page = client.get("/panel/aprobaciones").text
    assert TOOL in page
    assert "agente-comercial" in page
    assert "alto" in page
    assert "24 h 00 min" in page
    assert detail_url(approval_id) in page
    assert detail_url(decided) not in page  # solo pendientes


# --- Detalle y fricción deliberada --------------------------------------------------------


def test_detalle_muestra_contexto_y_oculta_la_justificacion(
    client: TestClient, gateway: Gateway
) -> None:
    approval_id = new_request(gateway)
    login(client, "ana.supervisora")
    page = client.get(detail_url(approval_id)).text
    for expected in (TOOL, "agente-comercial", "alto", "119000.0", "[CLIENTE_1]", "24 h 00 min"):
        assert expected in page
    assert f'href="{ODOO_URL}/odoo/account.move/13"' in page
    # Antes de la evaluación propia, la justificación del agente no está en la página.
    assert JUSTIFICATION_TEXT not in page
    assert 'name="evaluacion"' in page
    assert "/resolver" not in page


def test_evaluar_muestra_la_justificacion_y_la_decision(
    client: TestClient, gateway: Gateway, caplog: pytest.LogCaptureFixture
) -> None:
    approval_id = new_request(gateway)
    login(client, "ana.supervisora")
    with caplog.at_level(logging.INFO, logger="panel.auditoria"):
        response = evaluate(client, approval_id, "necesito_revisar")
    assert response.status_code == 303
    page = client.get(detail_url(approval_id)).text
    assert JUSTIFICATION_TEXT in page
    assert "Necesito revisar" in page
    assert "/resolver" in page
    assert "evaluacion=necesito_revisar" in audit_lines(caplog, "evaluacion_solicitud")[0]


def test_evaluacion_invalida(client: TestClient, gateway: Gateway) -> None:
    approval_id = new_request(gateway)
    login(client, "ana.supervisora")
    assert evaluate(client, approval_id, "da_igual").status_code == 400
    assert JUSTIFICATION_TEXT not in client.get(detail_url(approval_id)).text


def test_no_se_decide_sin_evaluacion(
    client: TestClient, gateway: Gateway, downstream: FakeDownstream
) -> None:
    approval_id = new_request(gateway)
    login(client, "ana.supervisora")
    response = resolve(client, approval_id, "aprobar")
    assert response.status_code == 409
    assert "Marca tu evaluación" in response.text
    assert gateway.approvals.get(approval_id).status == PENDING
    assert downstream.calls == []


def test_contenido_html_se_escapa(client: TestClient, gateway: Gateway) -> None:
    """PA-05: un texto con HTML (de Odoo o del agente) no se ejecuta en el panel."""
    approval_id = new_request(
        gateway, justification="<script>alert(1)</script>", args_masked={"nota": "<b>x</b>"}
    )
    login(client, "ana.supervisora")
    evaluate(client, approval_id)
    page = client.get(detail_url(approval_id)).text
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<b>x</b>" not in page


# --- Decisión (criterios de #51) ----------------------------------------------------------


def test_supervisor_aprueba_desde_una_pantalla_y_queda_auditado(
    client: TestClient,
    gateway: Gateway,
    downstream: FakeDownstream,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Criterios 1 y 2: revisa y resuelve en una pantalla; la decisión queda en la auditoría
    con el usuario y el comentario."""
    approval_id = new_request(gateway)
    login(client, "ana.supervisora")
    assert evaluate(client, approval_id).status_code == 303
    with caplog.at_level(logging.INFO, logger="panel.auditoria"):
        response = resolve(client, approval_id, "aprobar", "Orden de compra revisada.")
    assert response.status_code == 303
    assert response.headers["location"].endswith(detail_url(approval_id))

    # Se ejecutó una vez, con los argumentos de la solicitud, a nombre del usuario de la sesión.
    assert downstream.calls == [
        {"factura_id": 13, "monto_total": 119000.0, "cliente": "[CLIENTE_1]"}
    ]
    approval = gateway.approvals.get(approval_id)
    assert approval.status == EXECUTED
    assert approval.decided_by == "ana.supervisora"
    assert approval.decision_comment == "Orden de compra revisada."

    [line] = audit_lines(caplog, "decision_solicitud")
    assert "usuario=ana.supervisora" in line
    assert f"solicitud={approval_id}" in line
    assert "decision=aprobar" in line
    assert "evaluacion=de_acuerdo" in line
    assert 'comentario="Orden de compra revisada."' in line
    assert "resultado=ejecutada" in line

    outcomes = DecisionLog(tmp_path / "gateway_decisions.jsonl").read()
    assert [e["resultado"] for e in outcomes] == ["aprobada", "ejecutada"]
    assert "decidida por ana.supervisora" in outcomes[0]["motivo"]

    page = client.get(detail_url(approval_id)).text
    assert "ejecutada" in page
    assert "FAC/2026/00042" in page
    assert "/resolver" not in page


def test_rechazar_exige_comentario(
    client: TestClient, gateway: Gateway, downstream: FakeDownstream
) -> None:
    approval_id = new_request(gateway)
    login(client, "ana.supervisora")
    evaluate(client, approval_id, "en_desacuerdo")
    response = resolve(client, approval_id, "rechazar", "   ")
    assert response.status_code == 400
    assert "motivo del rechazo" in response.text
    assert gateway.approvals.get(approval_id).status == PENDING


def test_rechazar_no_ejecuta(
    client: TestClient,
    gateway: Gateway,
    downstream: FakeDownstream,
    caplog: pytest.LogCaptureFixture,
) -> None:
    approval_id = new_request(gateway)
    login(client, "ana.supervisora")
    evaluate(client, approval_id, "en_desacuerdo")
    with caplog.at_level(logging.INFO, logger="panel.auditoria"):
        assert resolve(client, approval_id, "rechazar", "Falta la OC.").status_code == 303
    approval = gateway.approvals.get(approval_id)
    assert (approval.status, approval.decided_by) == (REJECTED, "ana.supervisora")
    assert downstream.calls == []
    [line] = audit_lines(caplog, "decision_solicitud")
    assert 'comentario="Falta la OC."' in line and "resultado=rechazada" in line


def test_decision_invalida(client: TestClient, gateway: Gateway) -> None:
    approval_id = new_request(gateway)
    login(client, "ana.supervisora")
    evaluate(client, approval_id)
    assert resolve(client, approval_id, "ejecutar").status_code == 400
    assert resolve(client, approval_id, "aprobar", "x" * 1001).status_code == 400
    assert gateway.approvals.get(approval_id).status == PENDING


def test_no_se_ejecuta_dos_veces(
    app: FastAPI, gateway: Gateway, downstream: FakeDownstream
) -> None:
    """HU04: una solicitud ya resuelta no se ejecuta de nuevo (dos supervisores a la vez)."""
    approval_id = new_request(gateway)
    ana = TestClient(app, follow_redirects=False)
    luis = TestClient(app, follow_redirects=False)
    login(ana, "ana.supervisora")
    login(luis, "luis.supervisor")
    evaluate(ana, approval_id)
    evaluate(luis, approval_id)
    luis_token = csrf_from(luis, detail_url(approval_id))
    assert resolve(ana, approval_id, "aprobar").status_code == 303
    data = {"decision": "aprobar", "comentario": "", "csrf_token": luis_token}
    response = luis.post(f"{detail_url(approval_id)}/resolver", data=data)
    assert response.status_code == 409
    assert "ejecutada" in response.text
    assert len(downstream.calls) == 1
    assert gateway.approvals.get(approval_id).decided_by == "ana.supervisora"


# --- Seguridad: rol, CSRF y separación de funciones ---------------------------------------


def test_auditor_no_puede_resolver(
    client: TestClient,
    gateway: Gateway,
    downstream: FakeDownstream,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """PS-04 / PA-02: sin rol supervisor se rechaza (403) y queda registrado."""
    approval_id = new_request(gateway)
    login(client, "pedro.auditor")
    token = csrf_from(client, "/panel/")
    url = detail_url(approval_id)
    assert client.get(url).status_code == 403
    with caplog.at_level(logging.INFO, logger="panel.auditoria"):
        data = {"decision": "aprobar", "csrf_token": token}
        assert client.post(f"{url}/resolver", data=data).status_code == 403
    assert gateway.approvals.get(approval_id).status == PENDING
    assert downstream.calls == []
    assert "usuario=pedro.auditor" in audit_lines(caplog, "acceso_denegado")[0]


def test_resolver_sin_csrf_se_rechaza(
    client: TestClient, gateway: Gateway, downstream: FakeDownstream
) -> None:
    """PA-04: un formulario sin el token de la sesión no aprueba."""
    approval_id = new_request(gateway)
    login(client, "ana.supervisora")
    evaluate(client, approval_id)
    url = f"{detail_url(approval_id)}/resolver"
    assert client.post(url, data={"decision": "aprobar"}).status_code == 403
    data = {"decision": "aprobar", "csrf_token": "otro"}
    assert client.post(url, data=data).status_code == 403
    assert gateway.approvals.get(approval_id).status == PENDING
    assert downstream.calls == []


def test_no_resuelve_su_propia_solicitud(
    client: TestClient,
    gateway: Gateway,
    downstream: FakeDownstream,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """PS-05 / PA-03: quien pidió la acción no la resuelve, aunque tenga rol supervisor."""
    approval_id = new_request(gateway)
    login(client, "agente-comercial")
    evaluate(client, approval_id)
    with caplog.at_level(logging.INFO, logger="panel.auditoria"):
        response = resolve(client, approval_id, "aprobar")
    assert response.status_code == 403
    assert "no puede resolverla" in response.text
    assert gateway.approvals.get(approval_id).status == PENDING
    assert downstream.calls == []
    assert "resultado=rechazada" in audit_lines(caplog, "decision_solicitud")[0]


def test_solicitud_inexistente(client: TestClient) -> None:
    login(client, "ana.supervisora")
    response = client.get(detail_url("no-existe"))
    assert response.status_code == 404
    assert "No existe una solicitud" in response.text


def test_sin_gateway_la_cola_no_esta_disponible(settings: PanelSettings) -> None:
    app = FastAPI()
    app.mount("/panel", create_panel(settings))
    client = TestClient(app, follow_redirects=False)
    login(client, "ana.supervisora")
    response = client.get("/panel/aprobaciones")
    assert response.status_code == 503
    assert "no está disponible" in response.text


# --- Presentación -------------------------------------------------------------------------


def test_odoo_links(gateway: Gateway) -> None:
    approval = gateway.approvals.get(
        new_request(
            gateway,
            args_masked={"factura_id": 13, "cliente_id": True, "oportunidad_id": "7"},
            odoo_refs=["account.move:13", "res.partner:5", "mal formada", "x:1"],
        )
    )
    assert odoo_links(approval, "http://odoo.test/") == [
        ("account.move:13", "http://odoo.test/odoo/account.move/13"),
        ("res.partner:5", "http://odoo.test/odoo/res.partner/5"),
    ]


def test_remaining(gateway: Gateway) -> None:
    approval = gateway.approvals.get(new_request(gateway))
    assert remaining(approval, START + timedelta(hours=1, minutes=30)) == "22 h 30 min"
    assert remaining(approval, START + timedelta(hours=23, minutes=59, seconds=30)) == (
        "menos de 1 min"
    )


# --- Integración con el gateway -----------------------------------------------------------

POLICIES = """
default: deny
agents:
  agente-comercial:
    tools:
      uno.eco:
        risk: bajo
        escalate_if: {field: texto, eq: "validar", to: alto}
"""


def test_gateway_resuelve_desde_el_panel(settings: PanelSettings, tmp_path: Path) -> None:
    """El panel montado en el gateway decide con el mismo ``Gateway`` que ejecuta la acción."""
    gateway_settings = GatewaySettings(
        mcp_servers_path=write(tmp_path, "mcp_servers.yaml", TWO_SERVERS),
        policies_path=write(tmp_path, "policies.yaml", POLICIES),
        db_path=tmp_path / "gateway.db",
        decisions_log_path=tmp_path / "gateway_decisions.jsonl",
        downstream_timeout=10,
    )
    approval = ApprovalQueue(connect(tmp_path / "gateway.db")).create(
        agent_id="agente-comercial",
        tool="uno.eco",
        args_masked={"texto": "validar"},
        risk=Risk.ALTO,
        justification="Prueba del panel.",
    )
    with TestClient(create_app(gateway_settings, settings), follow_redirects=False) as client:
        login(client, "ana.supervisora")
        assert detail_url(approval.id) in client.get("/panel/aprobaciones").text
        evaluate(client, approval.id)
        assert resolve(client, approval.id, "aprobar").status_code == 303
        page = client.get(detail_url(approval.id)).text
    assert "ejecutada" in page
    assert "validar" in page
