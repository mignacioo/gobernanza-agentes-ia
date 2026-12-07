"""Cliente de Odoo sobre la API externa JSON-2 (ver ADR-005).

Los servidores MCP usan solo los métodos públicos de ``OdooClient``. Los detalles de
JSON-2 (rutas, cabeceras, códigos HTTP) quedan en los métodos privados, así que cambiar
de API en el futuro solo afecta a este archivo.

Ejemplo::

    with OdooClient() as odoo:
        clientes = odoo.search_read("res.partner", [["is_company", "=", True]], ["name"])
"""

from types import TracebackType
from typing import Any, Self

import httpx

from odoo_client.config import OdooSettings
from odoo_client.errors import OdooError, error_from_response

# Un dominio de Odoo es una lista de condiciones, por ejemplo [["name", "ilike", "acme"]].
# "type X = ..." (Python 3.12+) crea un alias de tipo: solo hace más legibles las anotaciones.
type Domain = list[Any]


class OdooClient:
    """Cliente síncrono de Odoo autenticado con la API key del usuario técnico."""

    def __init__(
        self,
        settings: OdooSettings | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """Prepara la conexión HTTP; no hace ninguna llamada a Odoo todavía.

        ``settings`` se lee de ``.env`` si no se entrega. ``transport`` reemplaza la red
        real y solo se usa en las pruebas unitarias (``httpx.MockTransport``).
        """
        # "A or B" devuelve A si es verdadero; si es None, evalúa y devuelve B.
        self._settings = settings or OdooSettings()
        # El "_" inicial marca atributos internos: el resto del código no debe tocarlos.
        self._max_retries = self._settings.max_retries
        # httpx.Client mantiene la conexión abierta entre llamadas (más rápido que abrir
        # una por petición) y agrega base_url y headers a cada petición automáticamente.
        self._http = httpx.Client(
            base_url=self._settings.url,
            headers={
                # get_secret_value() saca el texto real del SecretStr; solo se usa aquí.
                "Authorization": f"Bearer {self._settings.api_key.get_secret_value()}",
                "X-Odoo-Database": self._settings.db,
            },
            timeout=self._settings.timeout,
            transport=transport,  # None = red real
        )

    # --- Uso con "with" ------------------------------------------------------------------
    # __enter__ y __exit__ permiten escribir "with OdooClient() as odoo:". Al salir del
    # bloque, Python llama a __exit__ aunque haya ocurrido un error, y la conexión se cierra.

    def __enter__(self) -> Self:
        """Devuelve el propio cliente para usarlo dentro del bloque ``with``."""
        return self  # "Self" anota que devuelve un objeto de esta misma clase

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Cierra la conexión al salir del bloque ``with`` (haya error o no)."""
        # Python siempre pasa estos 3 argumentos (tipo, excepción y traza del error, o
        # None si no hubo error). Aquí no se usan: solo se cierra la conexión.
        self.close()

    def close(self) -> None:
        """Cierra la conexión HTTP. Úsalo si no creaste el cliente con ``with``."""
        self._http.close()

    # --- Operaciones públicas ------------------------------------------------------------

    def search_read(
        self,
        model: str,
        domain: Domain | None = None,
        fields: list[str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Busca registros que cumplan ``domain`` y devuelve los campos pedidos.

        Sin ``domain`` devuelve todos los registros visibles para el usuario técnico;
        sin ``fields``, todos los campos (más lento: conviene indicarlos).
        """
        return self.call(model, "search_read", domain=domain or [], fields=fields, limit=limit)

    def read(
        self, model: str, ids: list[int], fields: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Lee los registros con los ``ids`` indicados."""
        return self.call(model, "read", ids=ids, fields=fields)

    def create(self, model: str, values: dict[str, Any]) -> int:
        """Crea un registro con ``values`` y devuelve su id."""
        # JSON-2 recibe una lista de registros (vals_list) y devuelve la lista de ids;
        # aquí se crea uno solo, así que se envía [values] y se toma el primer id.
        ids = self.call(model, "create", vals_list=[values])
        return ids[0]

    def write(self, model: str, ids: list[int], values: dict[str, Any]) -> bool:
        """Modifica los registros ``ids`` con ``values``. Devuelve ``True`` si se aplicó."""
        return self.call(model, "write", ids=ids, vals=values)

    def call(self, model: str, method: str, ids: list[int] | None = None, **kwargs: Any) -> Any:
        """Ejecuta cualquier método público de un modelo de Odoo.

        ``ids`` son los registros sobre los que actúa el método (por ejemplo,
        ``action_post`` sobre facturas); el resto de los argumentos va por nombre, tal como
        los define el método en Odoo. Los argumentos con valor ``None`` no se envían, para
        que Odoo use sus valores por defecto.
        """
        # Comprensión de diccionario: copia kwargs sin las entradas cuyo valor es None.
        # Equivale a un for que va agregando solo los pares (clave, valor) que sirven.
        payload = {key: value for key, value in kwargs.items() if value is not None}
        if ids is not None:
            payload["ids"] = ids
        return self._post(f"/json/2/{model}/{method}", payload)

    # --- Detalles de JSON-2 (internos) ---------------------------------------------------

    def _post(self, path: str, payload: dict[str, Any]) -> Any:
        """Envía la petición, reintenta ante errores de conexión y traduce los errores.

        Solo se reintenta ``httpx.ConnectError``: en ese caso la petición nunca llegó a
        Odoo, así que repetirla es seguro. Ante un timeout no se reintenta, porque Odoo
        pudo haber ejecutado la operación (por ejemplo, un ``create``) y se duplicaría.
        """
        # range(n) produce 0, 1, ..., n-1: un intento inicial más max_retries reintentos.
        for attempt in range(self._max_retries + 1):
            try:
                response = self._http.post(path, json=payload)
                break  # Hubo respuesta (buena o mala): se sale del ciclo for
            except httpx.ConnectError as exc:
                if attempt == self._max_retries:  # Era el último intento: se rinde
                    # "raise ... from exc" encadena la excepción original para depurar.
                    raise OdooError(f"No se pudo conectar con Odoo: {exc}") from exc
                # Si no era el último, el for sigue con el siguiente intento.
            # El orden importa: ConnectError es subclase de HTTPError, así que debe ir
            # antes; si no, este except la capturaría primero y nunca se reintentaría.
            except httpx.HTTPError as exc:  # Timeout u otro error de red: sin reintento
                raise OdooError(f"Error de comunicación con Odoo: {exc}") from exc

        if response.is_success:  # True para los códigos 2xx
            return response.json()
        raise error_from_response(response.status_code, _json_or_none(response))


# Función de módulo (fuera de la clase): no usa self, así que no necesita ser un método.
def _json_or_none(response: httpx.Response) -> Any:
    """Devuelve el cuerpo como JSON, o ``None`` si no es JSON (por ejemplo, una página HTML)."""
    try:
        return response.json()
    except ValueError:  # response.json() lanza ValueError si el cuerpo no es JSON válido
        return None
