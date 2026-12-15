"""Pruebas unitarias de la bóveda de tokens cifrada (#45).

Todos los datos son ficticios (RS-DAT-03) y cada prueba genera su propia clave Fernet: nunca
se lee ``VAULT_KEY`` de ``.env``. El conjunto de datos de #26 se genera en memoria con
``build_dataset`` de ``scripts/seed_odoo.py``, sin conectarse a Odoo.
"""

import importlib.util
import sqlite3
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from gateway.db import connect
from gateway.masking.detectors import DataKind, SensitiveDataDetector, load_masking_config
from gateway.masking.vault import (
    TOKEN_PATTERN,
    TokenVault,
    UnknownTokenError,
    VaultError,
    load_vault_key,
)

ROOT = Path(__file__).resolve().parents[2]
MASKING_PATH = ROOT / "config" / "masking.yaml"
SEED_SCRIPT = ROOT / "scripts" / "seed_odoo.py"

RUT = "12.345.678-5"
EMAIL = "juan.perez@empresa-ficticia.cl"
PHONE = "+56 9 1234 5678"
ADDRESS = "Av. Siempre Viva 742, Ñuñoa"


def new_key() -> SecretStr:
    return SecretStr(Fernet.generate_key().decode())


@pytest.fixture(scope="module")
def detector() -> SensitiveDataDetector:
    """Detector con la configuración real del repositorio."""
    return SensitiveDataDetector(load_masking_config(MASKING_PATH))


@pytest.fixture
def key() -> SecretStr:
    return new_key()


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "gateway.db"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    yield conn
    conn.close()


@pytest.fixture
def vault(conn: sqlite3.Connection, key: SecretStr, detector: SensitiveDataDetector) -> TokenVault:
    return TokenVault(conn, key, detector)


# --- Tokens ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "kind", "prefix"),
    [
        (RUT, DataKind.RUT, "RUT"),
        (EMAIL, DataKind.EMAIL, "EMAIL"),
        (PHONE, DataKind.PHONE, "PHONE"),
        (ADDRESS, DataKind.ADDRESS, "ADDRESS"),
    ],
)
def test_token_has_type_and_six_hex_chars(
    vault: TokenVault, value: str, kind: DataKind, prefix: str
) -> None:
    token = vault.tokenize(value, kind)
    assert TOKEN_PATTERN.fullmatch(token)
    assert token.startswith(f"<{prefix}_")
    assert len(token) == len(f"<{prefix}_>") + 6
    assert value not in token


def test_same_value_gives_same_token(vault: TokenVault) -> None:
    assert vault.tokenize(RUT, DataKind.RUT) == vault.tokenize(RUT, "rut")


def test_token_is_stable_across_connections(db_path: Path, key: SecretStr) -> None:
    """El gateway se reinicia y el modelo sigue viendo el mismo token para el mismo RUT."""
    first = connect(db_path)
    token = TokenVault(first, key).tokenize(RUT, DataKind.RUT)
    first.close()
    second = connect(db_path)
    assert TokenVault(second, key).tokenize(RUT, DataKind.RUT) == token
    assert TokenVault(second, key).detokenize(token) == RUT
    second.close()


def test_token_is_deterministic_per_key(key: SecretStr) -> None:
    """Con la misma clave, dos bases distintas dan el mismo token (HMAC, no aleatorio)."""
    one = TokenVault(connect(":memory:"), key).tokenize(EMAIL, DataKind.EMAIL)
    two = TokenVault(connect(":memory:"), key).tokenize(EMAIL, DataKind.EMAIL)
    other_key = TokenVault(connect(":memory:"), new_key()).tokenize(EMAIL, DataKind.EMAIL)
    assert one == two
    assert one != other_key


def test_different_values_and_types_give_different_tokens(vault: TokenVault) -> None:
    tokens = {
        vault.tokenize(RUT, DataKind.RUT),
        vault.tokenize("11.111.111-1", DataKind.RUT),
        vault.tokenize(RUT, DataKind.ADDRESS),  # Mismo texto, otro tipo
    }
    assert len(tokens) == 3


def test_unknown_kind_is_rejected(vault: TokenVault) -> None:
    with pytest.raises(ValueError, match="pasaporte"):
        vault.tokenize("X123", "pasaporte")


def test_collision_gets_a_longer_token(
    vault: TokenVault, conn: sqlite3.Connection, key: SecretStr
) -> None:
    """Si el token de 6 caracteres ya es de otro valor, el nuevo recibe uno más largo."""
    probe = TokenVault(connect(":memory:"), key)  # Misma clave, otra base: mismo token
    short = probe.tokenize(PHONE, DataKind.PHONE)
    conn.execute(
        "INSERT INTO vault (token, type, digest, ciphertext, created_at)"
        " VALUES (?, 'phone', 'otro-digest', 'x', '2026-12-14T00:00:00+00:00')",
        (short,),
    )
    token = vault.tokenize(PHONE, DataKind.PHONE)
    assert token != short
    assert token.startswith(short[:-1])  # Mismo HMAC, dos caracteres más
    assert len(token) == len(short) + 2
    assert vault.detokenize(token) == PHONE
    assert vault.tokenize(PHONE, DataKind.PHONE) == token  # Y sigue siendo estable


# --- Recuperar el valor ------------------------------------------------------------------


@pytest.mark.parametrize("value", [RUT, EMAIL, PHONE, ADDRESS, "  con espacios  ", "ñandú 🦤"])
def test_detokenize_returns_the_original_value(vault: TokenVault, value: str) -> None:
    assert vault.detokenize(vault.tokenize(value, DataKind.ADDRESS)) == value


def test_unknown_token_raises(vault: TokenVault) -> None:
    with pytest.raises(UnknownTokenError, match="<RUT_000000>"):
        vault.detokenize("<RUT_000000>")


def test_wrong_key_cannot_decrypt(conn: sqlite3.Connection, vault: TokenVault) -> None:
    token = vault.tokenize(RUT, DataKind.RUT)
    with pytest.raises(VaultError, match="VAULT_KEY") as exc_info:
        TokenVault(conn, new_key()).detokenize(token)
    assert RUT not in str(exc_info.value)


# --- mask y unmask -----------------------------------------------------------------------

ROUNDTRIP_CASES = {
    "texto con RUT y correo (PU-02)": f"El cliente {RUT} escribió desde {EMAIL} ayer.",
    "texto con teléfono": f"Llamar al {PHONE} o al 9 8765 4321 después de las 15:00.",
    "texto sin datos sensibles": "Factura INV/2026/00057 por $119.000",
    "texto vacío": "",
    "registro de Odoo": {
        "id": 7,
        "name": "Comercial Los Aromos SpA",
        "vat": RUT,
        "email": EMAIL,
        "phone": PHONE,
        "mobile": False,
        "street": ADDRESS,
        "street2": None,
        "amount_total": 119000.0,
        "comment": f"Contacto: {EMAIL}, RUT {RUT}",
    },
    "lista de clientes anidada": {
        "clientes": [
            {"vat": "76.086.428-5", "email": "ventas@aromos.cl", "phone": "+56 2 2345 6789"},
            {"vat": RUT, "email": EMAIL, "contact_address": f"{ADDRESS}\nSantiago"},
        ],
        "total": 2,
    },
    "tupla y campo con espacios": ({"street": "  Calle Falsa 123  "}, f"rut {RUT}"),
    "campo sensible en mayúsculas": {"EMAIL": EMAIL, "Phone": PHONE},
    "mismo dato repetido": [RUT, RUT, {"vat": RUT}],
}


@pytest.mark.parametrize("data", ROUNDTRIP_CASES.values(), ids=ROUNDTRIP_CASES.keys())
def test_unmask_of_mask_returns_the_original(vault: TokenVault, data: object) -> None:
    """Criterio de aceptación: ``unmask(mask(x)) == x`` para todos los casos de prueba."""
    assert vault.unmask(vault.mask(data)) == data


@pytest.mark.parametrize("data", ROUNDTRIP_CASES.values(), ids=ROUNDTRIP_CASES.keys())
def test_mask_leaves_no_sensitive_data(
    vault: TokenVault, detector: SensitiveDataDetector, data: object
) -> None:
    """Lo enmascarado ya no tiene nada que los detectores consideren sensible fuera de tokens."""
    masked = vault.mask(data)
    for finding in detector.find_in_data(masked):
        assert TOKEN_PATTERN.fullmatch(finding.value.strip()), finding


def test_mask_replaces_values_with_tokens(vault: TokenVault) -> None:
    masked = vault.mask({"vat": RUT, "comment": f"RUT {RUT}", "name": "Los Aromos"})
    token = vault.tokenize(RUT, DataKind.RUT)
    assert masked == {"vat": token, "comment": f"RUT {token}", "name": "Los Aromos"}


def test_mask_keeps_structure_types_and_does_not_modify_input(vault: TokenVault) -> None:
    data = {"items": ({"email": EMAIL},), "ids": [1, 2], "ok": True}
    masked = vault.mask(data)
    assert isinstance(masked["items"], tuple)
    assert masked["ids"] == [1, 2] and masked["ok"] is True
    assert data == {"items": ({"email": EMAIL},), "ids": [1, 2], "ok": True}


def test_mask_is_idempotent(vault: TokenVault) -> None:
    """Enmascarar algo que ya trae tokens no los envuelve en otro token."""
    data = ROUNDTRIP_CASES["registro de Odoo"]
    once = vault.mask(data)
    assert vault.mask(once) == once


def test_sensitive_field_with_token_and_clear_text_masks_the_rest(vault: TokenVault) -> None:
    token = vault.tokenize("Calle Falsa 123", DataKind.ADDRESS)
    masked = vault.mask({"street": f"{token} depto 4"})
    assert masked["street"].startswith(f"{token} <ADDRESS_")
    assert "depto" not in masked["street"]
    assert vault.unmask(masked) == {"street": "Calle Falsa 123 depto 4"}


def test_number_in_sensitive_field_comes_back_as_text(vault: TokenVault) -> None:
    masked = vault.mask({"phone": 56912345678})
    assert TOKEN_PATTERN.fullmatch(masked["phone"])
    assert vault.unmask(masked) == {"phone": "56912345678"}


def test_unmask_rejects_unknown_tokens(vault: TokenVault) -> None:
    """Un token inventado por el modelo no llega a Odoo como si fuera un dato."""
    with pytest.raises(UnknownTokenError):
        vault.unmask({"partner_vat": "<RUT_abcdef>"})


def test_unmask_leaves_non_token_text_alone(vault: TokenVault) -> None:
    data = {"note": "<b>negrita</b> y <RUT_xyz> no son tokens", "n": 3}
    assert vault.unmask(data) == data


def test_mask_without_detector_raises(conn: sqlite3.Connection, key: SecretStr) -> None:
    with pytest.raises(VaultError, match="SensitiveDataDetector"):
        TokenVault(conn, key).mask("texto")


# --- Conjunto de datos de #26 ------------------------------------------------------------


@pytest.fixture(scope="module")
def seed_records() -> list[dict[str, str]]:
    """Clientes y contactos ficticios de ``scripts/seed_odoo.py`` (no usa Odoo)."""
    spec = importlib.util.spec_from_file_location("seed_odoo", SEED_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["seed_odoo"] = module  # dataclasses necesita el módulo registrado
    try:
        spec.loader.exec_module(module)
        dataset = module.build_dataset()
    finally:
        del sys.modules["seed_odoo"]
    return [
        {"name": c.name, "vat": c.vat, "email": c.email, "phone": c.phone, "street": c.street}
        for c in dataset.companies
    ] + [{"name": c.name, "email": c.email, "phone": c.phone} for c in dataset.contacts]


def sensitive_values(records: list[dict[str, str]]) -> set[str]:
    return {
        value
        for record in records
        for field, value in record.items()
        if field in {"vat", "email", "phone", "street"} and value
    }


def test_seed_dataset_roundtrip(vault: TokenVault, seed_records: list[dict[str, str]]) -> None:
    masked = vault.mask(seed_records)
    assert vault.unmask(masked) == seed_records
    text = repr(masked)
    assert not [value for value in sensitive_values(seed_records) if value in text]


# --- Sin datos en claro en la base ni en la clave ----------------------------------------


def test_database_has_no_sensitive_values_in_clear(
    vault: TokenVault, conn: sqlite3.Connection, db_path: Path, seed_records
) -> None:
    """Criterio de aceptación: la base de datos no contiene valores sensibles en claro."""
    vault.mask(seed_records)
    vault.mask(ROUNDTRIP_CASES["registro de Odoo"])
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    values = sensitive_values(seed_records) | {RUT, EMAIL, PHONE, ADDRESS}

    rows = conn.execute("SELECT token, type, digest, ciphertext, created_at FROM vault").fetchall()
    assert len(rows) >= len(values)
    columns = " ".join(str(column) for row in rows for column in row)
    assert not [value for value in values if value in columns]

    # Y tampoco en los bytes del archivo (incluido el WAL), por si quedó en otra parte.
    raw = b"".join(path.read_bytes() for path in db_path.parent.glob("gateway.db*"))
    assert not [value for value in values if value.encode() in raw]


def test_key_is_not_exposed(vault: TokenVault, key: SecretStr) -> None:
    secret = key.get_secret_value()
    assert secret not in repr(vault)
    assert secret not in str(vars(vault))


def test_load_vault_key_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("VAULT_KEY", key)
    loaded = load_vault_key()
    assert loaded.get_secret_value() == key
    assert key not in repr(loaded)


@pytest.mark.parametrize("value", ["", "no-es-una-clave", "c2hvcnQ="])
def test_invalid_key_is_rejected_without_showing_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str
) -> None:
    monkeypatch.chdir(tmp_path)  # Sin .env: solo cuenta la variable del proceso
    monkeypatch.setenv("VAULT_KEY", value)
    with pytest.raises(VaultError, match="VAULT_KEY") as exc_info:
        load_vault_key()
    if value:
        assert value not in str(exc_info.value)


def test_missing_key_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("VAULT_KEY", raising=False)
    with pytest.raises(VaultError, match="falta VAULT_KEY"):
        load_vault_key()
