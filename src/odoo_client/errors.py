"""Errores tipados del cliente de Odoo.

Quien use ``OdooClient`` captura estas excepciones en vez de revisar códigos HTTP, así no
depende de los detalles de la API JSON-2. Todas heredan de ``OdooError``, de modo que
``except OdooError`` captura cualquier error del cliente.

Los mensajes vienen de Odoo y pueden incluir nombres de registros (por ejemplo, el nombre
de un cliente). Por eso no se deben enviar al modelo sin pasar por el enmascaramiento del
gateway.
"""

from typing import Any


class OdooError(Exception):
    """Error genérico de Odoo o de la comunicación con Odoo.

    Además del mensaje guarda el código HTTP y el nombre de la excepción de Odoo, para
    que quien la capture pueda registrarlos en la auditoría.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        odoo_exception: str | None = None,
    ) -> None:
        """Guarda el mensaje y los datos del error devuelto por Odoo."""
        super().__init__(message)
        self.message = message
        self.status_code = status_code  # Código HTTP (None si ni siquiera hubo respuesta)
        self.odoo_exception = odoo_exception


class OdooAuthError(OdooError):
    """La API key es inválida, venció o fue revocada (HTTP 401 o AccessDenied)."""


class OdooPermissionError(OdooError):
    """El usuario técnico no tiene permiso para la operación (HTTP 403 AccessError)."""


class OdooNotFoundError(OdooError):
    """El modelo, el método o el registro no existe (HTTP 404)."""


def error_from_response(status_code: int, body: Any) -> OdooError:
    """Convierte una respuesta de error de JSON-2 en la excepción tipada que corresponde.

    ``body`` es el JSON de error de Odoo (``{"name": ..., "message":...}``) o cualquier
    otra cosa si la respuesta no era JSON. La función devuelve la excepción; quien la
    llama decide lanzarla con ``raise``.
    """
    name = str(body.get("name", "")) if isinstance(body, dict) else ""
    message = str(body.get("message", "")) if isinstance(body, dict) else ""
    message = message or f"Odoo respondió HTTP {status_code}"
    data = {"status_code": status_code, "odoo_exception": name or None}

    if status_code == 401 or name.endswith("AccessDenied"):
        return OdooAuthError(message, **data)
    if status_code == 403:
        return OdooPermissionError(message, **data)
    if status_code == 404:
        return OdooNotFoundError(message, **data)
    return OdooError(message, **data)
