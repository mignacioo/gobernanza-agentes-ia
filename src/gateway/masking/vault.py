"""Bóveda de tokens cifrada: reemplaza datos sensibles por tokens reversibles (RS-DAT-01).

El modelo nunca ve un RUT, correo, teléfono o dirección: ve un token como ``<RUT_7f3a9c>``.
El valor real queda solo en el equipo local, cifrado en la tabla ``vault`` de
``data/gateway.db`` (ADR-003, ADR-004), y el gateway lo recupera para ejecutar en Odoo.

- **Token determinista:** ``HMAC-SHA256(clave, tipo + valor)``. El mismo dato da siempre el
  mismo token, así el modelo puede razonar con él («el cliente <RUT_7f3a9c> tiene dos facturas»)
  sin poder deducir el valor. El token usa los primeros 6 caracteres del HMAC; si dos valores
  distintos chocan, el segundo recibe un token más largo.
- **Valor cifrado con Fernet** (AES-128-CBC + HMAC-SHA256). La base guarda el token, el tipo,
  el HMAC completo (para encontrar el token de un valor sin descifrar) y el valor cifrado:
  ninguna columna tiene el dato en claro.
- **Una sola clave** (``VAULT_KEY`` en ``.env``): de ella se derivan con HKDF la clave del HMAC
  y, por separado, se usa como clave Fernet. Así la clave de cifrado no se reutiliza en el HMAC.
  La clave no se registra, no aparece en ``repr`` ni en los mensajes de error.

``mask`` y ``unmask`` recorren diccionarios, listas y textos: ``mask`` usa los detectores de la
#44 para encontrar los datos y ``unmask`` busca tokens en los textos. Un número en un campo
sensible se enmascara como texto y vuelve como texto (en Odoo esos campos son de texto).
"""

import base64
import hashlib
import hmac
import re
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import Field, SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from gateway.masking.detectors import DataKind, DataPath, Finding, SensitiveDataDetector

# Largo mínimo del sufijo hexadecimal del token (24 bits) y máximo al resolver colisiones.
TOKEN_MIN_HEX = 6
TOKEN_MAX_HEX = 64  # Largo completo de un SHA-256 en hexadecimal

# Contexto de HKDF: separa la clave del HMAC de la clave Fernet aunque ambas vengan de VAULT_KEY.
_HMAC_KEY_INFO = b"gobernanza-agentes-ia/vault/token-hmac"

# Token dentro de un texto: <RUT_7f3a9c>, <EMAIL_0b12ff>…
_TOKEN_KINDS = "|".join(kind.upper() for kind in DataKind)
TOKEN_PATTERN = re.compile(rf"<({_TOKEN_KINDS})_[0-9a-f]{{{TOKEN_MIN_HEX},{TOKEN_MAX_HEX}}}>")

VAULT_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS vault (
    token      TEXT PRIMARY KEY,          -- <RUT_7f3a9c>
    type       TEXT NOT NULL
               CHECK (type IN ({", ".join(f"'{kind}'" for kind in DataKind)})),
    digest     TEXT NOT NULL UNIQUE,      -- HMAC-SHA256 completo (hex): busca el token de un valor
    ciphertext TEXT NOT NULL,             -- Valor real cifrado con Fernet (VAULT_KEY)
    created_at TEXT NOT NULL              -- ISO 8601 en UTC
);
"""


class VaultError(Exception):
    """Error de la bóveda. Su mensaje nunca incluye la clave ni un valor sensible."""


class UnknownTokenError(VaultError):
    """El token no está en la bóveda: el modelo lo inventó o viene de otra base."""


class VaultSettings(BaseSettings):
    """Clave de la bóveda, leída de ``VAULT_KEY`` (variable de entorno o ``.env``)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    vault_key: SecretStr = Field(min_length=1)


def load_vault_key() -> SecretStr:
    """Lee ``VAULT_KEY``; lanza ``VaultError`` si falta o no es una clave Fernet válida."""
    try:
        key = VaultSettings().vault_key  # type: ignore[call-arg]  # la completa el entorno
    except ValidationError as exc:
        raise VaultError("falta VAULT_KEY en .env (ver .env.example para generarla)") from exc
    _fernet_key_bytes(key)  # Valida el formato antes de usarla
    return key


def _fernet_key_bytes(key: SecretStr) -> bytes:
    """Decodifica la clave Fernet (32 bytes en base64 URL-safe) sin exponer su valor."""
    try:
        raw = base64.urlsafe_b64decode(key.get_secret_value().encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        raw = b""
    if len(raw) != 32:
        # «from None»: la excepción original podría contener la clave.
        raise VaultError("VAULT_KEY no es una clave Fernet válida (32 bytes en base64)") from None
    return raw


class TokenVault:
    """Tokeniza datos sensibles y guarda su valor real cifrado en SQLite.

    ``conn`` es una conexión de ``gateway.db.connect``; la tabla ``vault`` se crea si no
    existe. ``detector`` solo hace falta para ``mask``.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        key: SecretStr,
        detector: SensitiveDataDetector | None = None,
    ) -> None:
        raw_key = _fernet_key_bytes(key)
        self._fernet = Fernet(key.get_secret_value())
        self._hmac_key = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=None, info=_HMAC_KEY_INFO
        ).derive(raw_key)
        self._conn = conn
        self._detector = detector
        self._lock = threading.Lock()  # Una sola escritura a la vez desde este proceso
        conn.executescript(VAULT_SCHEMA)

    def __repr__(self) -> str:
        return "TokenVault()"  # Sin la clave ni la conexión

    # --- Un valor ----------------------------------------------------------------------

    def tokenize(self, value: str, kind: DataKind | str) -> str:
        """Devuelve el token de ``value``; lo guarda cifrado la primera vez que aparece."""
        kind = DataKind(kind)
        digest = hmac.new(self._hmac_key, f"{kind}\x00{value}".encode(), hashlib.sha256).hexdigest()
        with self._lock:
            existing = self._token_for_digest(digest)
            if existing is not None:
                return existing
            ciphertext = self._fernet.encrypt(value.encode()).decode("ascii")
            created_at = datetime.now(UTC).isoformat()
            for length in range(TOKEN_MIN_HEX, TOKEN_MAX_HEX + 1, 2):
                token = f"<{kind.upper()}_{digest[:length]}>"
                try:
                    self._conn.execute(
                        "INSERT INTO vault (token, type, digest, ciphertext, created_at)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (token, kind.value, digest, ciphertext, created_at),
                    )
                except sqlite3.IntegrityError:
                    # Otro proceso lo guardó recién, o el token ya es de otro valor (colisión).
                    existing = self._token_for_digest(digest)
                    if existing is not None:
                        return existing
                    continue
                return token
        raise VaultError(f"no se pudo asignar un token de tipo {kind}")  # pragma: no cover

    def detokenize(self, token: str) -> str:
        """Devuelve el valor real de ``token``; ``UnknownTokenError`` si no existe."""
        row = self._conn.execute(
            "SELECT ciphertext FROM vault WHERE token = ?", (token,)
        ).fetchone()
        if row is None:
            raise UnknownTokenError(f"token desconocido: {token}")
        try:
            return self._fernet.decrypt(row[0].encode("ascii")).decode()
        except InvalidToken:
            raise VaultError(
                f"no se pudo descifrar {token}: VAULT_KEY no es la clave con que se guardó"
            ) from None

    # --- Estructuras y textos ----------------------------------------------------------

    def mask(self, data: Any) -> Any:
        """Copia ``data`` con cada dato sensible reemplazado por su token.

        Acepta un texto o una estructura de diccionarios, listas y tuplas (las claves de los
        diccionarios no se modifican). Los tokens que ya trae ``data`` se respetan, así que
        enmascarar dos veces da el mismo resultado.
        """
        if self._detector is None:
            raise VaultError("la bóveda necesita un SensitiveDataDetector para enmascarar")
        by_path: dict[DataPath, list[Finding]] = defaultdict(list)
        for finding in self._detector.find_in_data(data):
            by_path[finding.path].append(finding)
        return self._mask_value(data, (), by_path)

    def unmask(self, data: Any) -> Any:
        """Copia ``data`` con cada token reemplazado por su valor real.

        Lanza ``UnknownTokenError`` si encuentra un token que no está en la bóveda, para que
        un token inventado no llegue a Odoo como si fuera un dato.
        """
        if isinstance(data, str):
            return TOKEN_PATTERN.sub(lambda match: self.detokenize(match.group()), data)
        if isinstance(data, Mapping):
            return {key: self.unmask(item) for key, item in data.items()}
        if isinstance(data, list | tuple):
            return type(data)(self.unmask(item) for item in data)
        return data

    def _mask_value(
        self, value: Any, path: DataPath, by_path: Mapping[DataPath, list[Finding]]
    ) -> Any:
        if isinstance(value, Mapping):
            return {
                key: self._mask_value(item, (*path, key), by_path) for key, item in value.items()
            }
        if isinstance(value, list | tuple):
            return type(value)(
                self._mask_value(item, (*path, index), by_path) for index, item in enumerate(value)
            )
        findings = by_path.get(path)
        if not findings:
            return value
        if not isinstance(value, str):
            # Número en un campo sensible: el hallazgo cubre str(value) completo.
            return self.tokenize(findings[0].value, findings[0].kind)
        return self._mask_text(value, findings)

    def _mask_text(self, text: str, findings: list[Finding]) -> str:
        """Reemplaza los hallazgos de ``text`` por tokens, sin volver a enmascarar tokens.

        Se reemplaza de atrás hacia adelante para que las posiciones anteriores sigan
        valiendo. Los espacios al borde de un campo quedan fuera del token.
        """
        token_spans = [match.span() for match in TOKEN_PATTERN.finditer(text)]
        for finding in sorted(findings, key=lambda f: f.start, reverse=True):
            for start, end in reversed(_outside(finding.start, finding.end, token_spans)):
                segment = text[start:end]
                value = segment.strip()
                if not value:
                    continue
                start += len(segment) - len(segment.lstrip())
                end = start + len(value)
                text = text[:start] + self.tokenize(value, finding.kind) + text[end:]
        return text

    def _token_for_digest(self, digest: str) -> str | None:
        row = self._conn.execute("SELECT token FROM vault WHERE digest = ?", (digest,)).fetchone()
        return None if row is None else row[0]


def _outside(start: int, end: int, spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Tramos de ``[start, end)`` que no caen dentro de ninguno de ``spans`` (ordenados)."""
    segments: list[tuple[int, int]] = []
    for span_start, span_end in spans:
        if span_end <= start or span_start >= end:
            continue
        if span_start > start:
            segments.append((start, span_start))
        start = max(start, span_end)
    if start < end:
        segments.append((start, end))
    return segments
