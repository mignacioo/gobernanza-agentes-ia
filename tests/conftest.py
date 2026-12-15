"""Configuración común de todas las pruebas.

El gateway no arranca sin ``VAULT_KEY`` (#46). Las pruebas usan una clave propia, generada al
iniciar la sesión y puesta solo en el entorno de este proceso (y de los subprocesos que lance):
nunca leen ni modifican la clave de ``.env``, porque la variable de entorno tiene prioridad.
"""

from collections.abc import Iterator

import pytest
from cryptography.fernet import Fernet


@pytest.fixture(autouse=True, scope="session")
def test_vault_key() -> Iterator[str]:
    """Clave Fernet de prueba en ``VAULT_KEY`` durante toda la sesión."""
    key = Fernet.generate_key().decode("ascii")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VAULT_KEY", key)
        yield key
