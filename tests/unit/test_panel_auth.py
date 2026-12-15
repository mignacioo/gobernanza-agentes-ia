"""Pruebas del panel: autenticación, roles, CSRF, expiración, bloqueo y auditoría (#50).

El panel se monta bajo ``/panel`` en una aplicación FastAPI vacía (igual que en el gateway) y se
prueba con ``TestClient``. Los hashes usan 4 rondas de bcrypt para que las pruebas sean rápidas.
"""

import importlib.util
import logging
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from common.config import ConfigError
from gateway.app import create_app
from gateway.settings import GatewaySettings
from panel.app import create_panel, mount_panel
from panel.settings import PanelSettings
from panel.users import Role, hash_password, load_users, save_user

# Datos ficticios: claves de prueba generadas solo para estas pruebas.
SECRET = "clave-de-prueba-del-panel-0123456789abcdef"  # noqa: S105 (ficticia)
PASSWORDS = {
    "ana.supervisora": "supervisora-de-prueba-1",
    "pedro.auditor": "auditor-de-prueba-123",
    "carla.admin": "administradora-prueba-1",
}
ROLES = {
    "ana.supervisora": Role.SUPERVISOR,
    "pedro.auditor": Role.AUDITOR,
    "carla.admin": Role.ADMIN,
}


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, minutes: float) -> None:
        self.now += minutes * 60


@pytest.fixture(scope="module")
def users_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("panel") / "users.yaml"
    for username, password in PASSWORDS.items():
        save_user(path, username, hash_password(password, rounds=4), ROLES[username])
    return path


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def settings(users_file: Path) -> PanelSettings:
    return PanelSettings(secret_key=SecretStr(SECRET), users_path=users_file, _env_file=None)


@pytest.fixture
def client(settings: PanelSettings, clock: FakeClock) -> TestClient:
    app = FastAPI()
    app.mount("/panel", create_panel(settings, clock=clock))
    return TestClient(app, follow_redirects=False)


def load_script():
    """Carga ``scripts/crear_usuario.py`` (scripts/ no es un paquete)."""
    spec = importlib.util.spec_from_file_location("crear_usuario", "scripts/crear_usuario.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def csrf_from(client: TestClient, url: str = "/panel/login") -> str:
    html = client.get(url).text
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "el formulario no trae token CSRF"
    return match.group(1)


def login(client: TestClient, username: str, password: str | None = None):
    token = csrf_from(client)
    data = {"username": username, "password": password or PASSWORDS[username], "csrf_token": token}
    return client.post("/panel/login", data=data)


# --- Criterio 1: sin sesión se redirige al inicio de sesión -------------------------------


@pytest.mark.parametrize("path", ["/panel/", "/panel/aprobaciones"])
def test_sin_sesion_redirige_al_login(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 303
    assert response.headers["location"].endswith("/panel/login")


def test_cookie_manipulada_no_da_sesion(client: TestClient) -> None:
    client.cookies.set("panel_session", "eyJ1c3VhcmlvIjogImFuYS5zdXBlcnZpc29yYSJ9.falsa.firma")
    assert client.get("/panel/").status_code == 303


def test_login_correcto_da_acceso(client: TestClient) -> None:
    response = login(client, "ana.supervisora")
    assert response.status_code == 303
    assert response.headers["location"].endswith("/panel/")
    page = client.get("/panel/")
    assert page.status_code == 200
    assert "ana.supervisora" in page.text
    assert "/panel/aprobaciones" in page.text  # el supervisor ve el enlace


def test_cookie_de_sesion_es_httponly_y_samesite(client: TestClient) -> None:
    cookie = login(client, "ana.supervisora").headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    assert "path=/panel" in cookie


@pytest.mark.parametrize(
    ("username", "password"),
    [("ana.supervisora", "contraseña-incorrecta"), ("nadie", "cualquier-cosa-123")],
)
def test_login_incorrecto_mismo_mensaje(client: TestClient, username: str, password: str) -> None:
    response = login(client, username, password)
    assert response.status_code == 401
    assert "Usuario o contraseña incorrectos." in response.text
    assert client.get("/panel/").status_code == 303


# --- Criterio 2: un auditor no puede acceder a acciones de aprobación (403) ---------------


def test_auditor_no_accede_a_aprobaciones(client: TestClient) -> None:
    login(client, "pedro.auditor")
    assert client.get("/panel/").status_code == 200
    response = client.get("/panel/aprobaciones")
    assert response.status_code == 403
    assert "Acceso denegado" in response.text


def test_auditor_no_ve_el_enlace_pero_el_control_es_del_servidor(client: TestClient) -> None:
    login(client, "pedro.auditor")
    assert "/panel/aprobaciones" not in client.get("/panel/").text
    # Aun escribiendo la URL a mano, el servidor responde 403 (no depende del botón).
    assert client.get("/panel/aprobaciones").status_code == 403


# El supervisor pasa el control de rol; responde 503 porque este panel se crea sin la cola del
# gateway (la vista completa se prueba en test_panel_approvals.py).
@pytest.mark.parametrize(("username", "status"), [("ana.supervisora", 503), ("carla.admin", 403)])
def test_aprobaciones_solo_para_supervisor(client: TestClient, username: str, status: int) -> None:
    login(client, username)
    assert client.get("/panel/aprobaciones").status_code == status


# --- Sesión: expiración y cierre ----------------------------------------------------------


def test_sesion_expira_tras_30_minutos_de_inactividad(client: TestClient, clock: FakeClock) -> None:
    login(client, "ana.supervisora")
    clock.advance(29)
    assert client.get("/panel/").status_code == 200  # la actividad renueva la sesión
    clock.advance(29)
    assert client.get("/panel/").status_code == 200
    clock.advance(31)
    assert client.get("/panel/").status_code == 303


def test_cerrar_sesion(client: TestClient) -> None:
    login(client, "ana.supervisora")
    token = csrf_from(client, "/panel/")
    response = client.post("/panel/logout", data={"csrf_token": token})
    assert response.status_code == 303
    assert response.headers["location"].endswith("/panel/login")
    assert client.get("/panel/").status_code == 303


# --- CSRF ---------------------------------------------------------------------------------


def test_login_sin_token_csrf_se_rechaza(client: TestClient) -> None:
    client.get("/panel/login")
    data = {"username": "ana.supervisora", "password": PASSWORDS["ana.supervisora"]}
    assert client.post("/panel/login", data=data).status_code == 403
    assert client.get("/panel/").status_code == 303


def test_logout_con_token_csrf_falso_se_rechaza(client: TestClient) -> None:
    login(client, "ana.supervisora")
    assert client.post("/panel/logout", data={"csrf_token": "falso"}).status_code == 403
    assert client.get("/panel/").status_code == 200


# --- Bloqueo por intentos fallidos (PA-01) ------------------------------------------------


def test_bloqueo_tras_5_intentos_fallidos(client: TestClient, clock: FakeClock) -> None:
    for _ in range(4):
        assert login(client, "ana.supervisora", "incorrecta-000000").status_code == 401
    assert login(client, "ana.supervisora", "incorrecta-000000").status_code == 429
    # Bloqueado: ni la contraseña correcta entra.
    assert login(client, "ana.supervisora").status_code == 429
    clock.advance(15)
    assert login(client, "ana.supervisora").status_code == 303


# --- Auditoría (RS-AUD-02) ----------------------------------------------------------------


def test_inicio_y_cierre_quedan_en_auditoria_sin_contrasenas(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="panel.auditoria")
    login(client, "ana.supervisora", "incorrecta-000000")
    login(client, PASSWORDS["pedro.auditor"], "otra-cosa-0000")  # contraseña en el campo usuario
    login(client, "ana.supervisora")
    client.post("/panel/logout", data={"csrf_token": csrf_from(client, "/panel/")})

    messages = [r.getMessage() for r in caplog.records if r.name == "panel.auditoria"]
    joined = "\n".join(messages)
    assert "evento=inicio_sesion usuario=ana.supervisora resultado=fallido" in joined
    assert "evento=inicio_sesion usuario=<desconocido> resultado=fallido" in joined
    assert "evento=inicio_sesion usuario=ana.supervisora resultado=exito" in joined
    assert "evento=cierre_sesion usuario=ana.supervisora" in joined
    for secret in [*PASSWORDS.values(), "incorrecta-000000", "otra-cosa-0000", SECRET]:
        assert secret not in joined


# --- Usuarios y configuración -------------------------------------------------------------


def test_users_yaml_guarda_solo_hashes(users_file: Path) -> None:
    content = users_file.read_text(encoding="utf-8")
    for password in PASSWORDS.values():
        assert password not in content
    users = load_users(users_file).users
    assert {name: user.role for name, user in users.items()} == ROLES


def test_users_yaml_versionado_es_valido() -> None:
    load_users("config/users.yaml")


def test_rol_desconocido_se_rechaza(tmp_path: Path) -> None:
    path = tmp_path / "users.yaml"
    path.write_text(
        f"users:\n  x:\n    password_hash: '{hash_password('a' * 12, 4)}'\n"
        "    role: superusuario\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="role"):
        load_users(path)


@pytest.mark.parametrize("password", ["corta", "x" * 73])
def test_politica_de_contrasena(password: str) -> None:
    with pytest.raises(ValueError, match="contraseña"):
        hash_password(password, rounds=4)


def test_clave_corta_impide_crear_el_panel(users_file: Path) -> None:
    settings = PanelSettings(secret_key=SecretStr("corta"), users_path=users_file, _env_file=None)
    with pytest.raises(ValueError, match="PANEL_SECRET_KEY"):
        create_panel(settings)


def test_sin_clave_el_panel_no_se_monta(users_file: Path) -> None:
    app = FastAPI()
    settings = PanelSettings(secret_key=SecretStr(""), users_path=users_file, _env_file=None)
    assert mount_panel(app, settings) is False
    assert TestClient(app).get("/panel/login").status_code == 404


def test_crear_usuario_script(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    crear_usuario = load_script()
    path = tmp_path / "users.yaml"
    password = "nueva-clave-de-prueba"  # noqa: S105 (ficticia)
    code = crear_usuario.main(
        ["luis.supervisor", "supervisor", "--archivo", str(path)], read_password=lambda _: password
    )
    assert code == 0
    assert password not in capsys.readouterr().out
    assert password not in path.read_text(encoding="utf-8")
    assert load_users(path).users["luis.supervisor"].role is Role.SUPERVISOR


def test_crear_usuario_contrasenas_distintas(tmp_path: Path) -> None:
    crear_usuario = load_script()
    answers = iter(["primera-clave-larga", "segunda-clave-larga"])
    code = crear_usuario.main(
        ["luis.supervisor", "auditor", "--archivo", str(tmp_path / "u.yaml")],
        read_password=lambda _: next(answers),
    )
    assert code == 1
    assert not (tmp_path / "u.yaml").exists()


def test_gateway_monta_el_panel(settings: PanelSettings, tmp_path: Path) -> None:
    app = create_app(GatewaySettings(db_path=tmp_path / "gateway.db"), settings)
    client = TestClient(app, follow_redirects=False)
    assert client.get("/panel/").headers["location"].endswith("/panel/login")
    assert client.get("/panel/login").status_code == 200
