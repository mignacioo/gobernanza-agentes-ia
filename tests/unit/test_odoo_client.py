"""Pruebas unitarias de OdooClient sin Odoo real.

``httpx.MockTransport`` reemplaza la red: en vez de enviar la petición, llama a una
función nuestra que la inspecciona y devuelve una respuesta preparada. Así se prueba qué
envía el cliente y cómo interpreta cada respuesta, sin depender de Docker.
"""

import json
from collections.abc import Callable

import httpx
import pytest

from odoo_client import (
    OdooAuthError,
    OdooClient,
    OdooError,
    OdooNotFoundError,
    OdooPermissionError,
    OdooSettings,
)

# Valores ficticios: nunca se conectan a nada real. Al pasarlos directamente,
# OdooSettings no los lee del .env.
SETTINGS = OdooSettings(url="http://odoo.test", db="pruebas", api_key="clave-de-prueba")

# Alias de tipo: una función que recibe una petición y devuelve una respuesta.
# Callable[[argumentos], retorno] describe el "tipo" de una función.
type Handler = Callable[[httpx.Request], httpx.Response]


def make_client(handler: Handler, settings: OdooSettings = SETTINGS) -> OdooClient:
    """Crea un cliente cuya "red" es la función ``handler``."""
    return OdooClient(settings, transport=httpx.MockTransport(handler))


def odoo_error(status: int, name: str, message: str = "mensaje de Odoo") -> httpx.Response:
    """Arma una respuesta de error con el mismo formato JSON que usa Odoo."""
    return httpx.Response(status, json={"name": name, "message": message})


def test_sends_auth_headers_and_named_arguments() -> None:
    """La petición va a /json/2/<modelo>/<método> con la key, la base y los argumentos."""
    seen: list[httpx.Request] = []  # Guarda las peticiones que recibió el handler

    # Función definida dentro de otra: puede usar "seen", que es de la función de afuera.
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[{"id": 1, "name": "Cliente"}])

    with make_client(handler) as odoo:
        result = odoo.search_read("res.partner", [["is_company", "=", True]], ["name"], limit=5)

    request = seen[0]
    assert result == [{"id": 1, "name": "Cliente"}]
    assert request.url.path == "/json/2/res.partner/search_read"
    assert request.headers["Authorization"] == "Bearer clave-de-prueba"
    assert request.headers["X-Odoo-Database"] == "pruebas"
    # json.loads convierte el cuerpo (texto JSON) en un diccionario de Python para compararlo.
    assert json.loads(request.content) == {
        "domain": [["is_company", "=", True]],
        "fields": ["name"],
        "limit": 5,
    }


def test_call_omits_none_arguments_and_sends_ids() -> None:
    """Los argumentos None no se envían y ``ids`` se agrega al cuerpo."""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=[{"id": 7, "state": "posted"}])

    with make_client(handler) as odoo:
        odoo.read("account.move", [7], fields=None)

    assert bodies == [{"ids": [7]}]  # "fields" no aparece porque era None


def test_create_returns_single_id() -> None:
    """``create`` envía vals_list con un registro y devuelve el id, no la lista."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"vals_list": [{"name": "Oportunidad"}]}
        return httpx.Response(200, json=[42])

    with make_client(handler) as odoo:
        assert odoo.create("crm.lead", {"name": "Oportunidad"}) == 42


# parametrize ejecuta la misma prueba una vez por cada tupla de la lista: los valores de
# cada tupla llegan como los parámetros status, name y expected.
@pytest.mark.parametrize(
    ("status", "name", "expected"),
    [
        (401, "werkzeug.exceptions.Unauthorized", OdooAuthError),
        (403, "odoo.exceptions.AccessDenied", OdooAuthError),
        (403, "odoo.exceptions.AccessError", OdooPermissionError),
        (404, "werkzeug.exceptions.NotFound", OdooNotFoundError),
        (422, "odoo.exceptions.ValidationError", OdooError),
        (500, "builtins.Exception", OdooError),
    ],
)
def test_http_errors_map_to_typed_exceptions(
    status: int, name: str, expected: type[OdooError]
) -> None:
    """Cada código de error de Odoo se traduce en su excepción tipada."""
    # "lambda request: ..." es una función anónima de una sola línea: recibe la petición
    # y devuelve la respuesta de error, sin necesidad de escribir un def aparte.
    with make_client(lambda request: odoo_error(status, name)) as odoo:
        # pytest.raises verifica que el bloque lance esa excepción (o una subclase);
        # "as caught" guarda la excepción capturada para revisarla después.
        with pytest.raises(expected) as caught:
            odoo.call("res.partner", "unlink", ids=[1])

    # type(...) is expected: comprueba el tipo exacto (no basta con ser subclase).
    assert type(caught.value) is expected
    assert caught.value.status_code == status
    assert caught.value.odoo_exception == name
    assert caught.value.message == "mensaje de Odoo"  # Esta línea habría detectado "mesagge"


def test_non_json_error_still_raises_typed_exception() -> None:
    """Una respuesta de error que no es JSON (por ejemplo, HTML) también se traduce."""
    with make_client(lambda request: httpx.Response(404, text="<html>")) as odoo:
        # match="..." además exige que el mensaje de la excepción contenga ese texto.
        with pytest.raises(OdooNotFoundError, match="HTTP 404"):
            odoo.call("res.partner", "metodo_inexistente")


def test_retries_once_after_connection_error() -> None:
    """Ante un error de conexión reintenta y, si el reintento funciona, devuelve el resultado."""
    # Diccionario para poder modificar el contador desde la función interna: reasignar un
    # entero de afuera ("count += 1") no se puede, pero cambiar un valor del dict sí.
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:  # El primer intento falla como si Odoo estuviera caído
            raise httpx.ConnectError("conexión rechazada", request=request)
        return httpx.Response(200, json=True)

    with make_client(handler) as odoo:
        assert odoo.write("crm.lead", [1], {"name": "Nuevo"}) is True
    assert attempts["count"] == 2


def test_gives_up_after_max_retries() -> None:
    """Si todos los intentos fallan por conexión, lanza OdooError sin seguir intentando."""
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        raise httpx.ConnectError("conexión rechazada", request=request)

    # model_copy(update=...) crea una copia de la configuración con un valor cambiado.
    settings = SETTINGS.model_copy(update={"max_retries": 2})
    with make_client(handler, settings) as odoo:
        with pytest.raises(OdooError, match="No se pudo conectar"):
            odoo.search_read("res.partner")
    assert attempts["count"] == 3  # 1 intento + 2 reintentos


def test_does_not_retry_on_timeout() -> None:
    """Un timeout no se reintenta: Odoo pudo haber ejecutado la operación."""
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        raise httpx.ReadTimeout("sin respuesta", request=request)

    with make_client(handler) as odoo:
        with pytest.raises(OdooError, match="comunicación"):
            odoo.create("crm.lead", {"name": "Oportunidad"})
    assert attempts["count"] == 1  # Un solo intento: no hubo reintento
