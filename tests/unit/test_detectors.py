"""Pruebas unitarias de los detectores de datos sensibles (#44).

Todos los datos son ficticios (RS-DAT-03). El conjunto de datos de #26 se genera en memoria
con ``build_dataset`` de ``scripts/seed_odoo.py``, sin conectarse a Odoo.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

from common.config import ConfigError
from gateway.masking.detectors import (
    DataKind,
    Finding,
    MaskingConfig,
    SensitiveDataDetector,
    load_masking_config,
)

ROOT = Path(__file__).resolve().parents[2]
MASKING_PATH = ROOT / "config" / "masking.yaml"
SEED_SCRIPT = ROOT / "scripts" / "seed_odoo.py"


@pytest.fixture(scope="module")
def detector() -> SensitiveDataDetector:
    """Detector con la configuración real del repositorio."""
    return SensitiveDataDetector(load_masking_config(MASKING_PATH))


def kinds_and_values(findings: list[Finding]) -> list[tuple[DataKind, str]]:
    return [(finding.kind, finding.value) for finding in findings]


# --- Configuración -----------------------------------------------------------------------


def test_repository_config_is_valid() -> None:
    """``config/masking.yaml`` declara los campos de la especificación y los tres patrones."""
    config = load_masking_config(MASKING_PATH)
    expected = {
        DataKind.RUT: {"vat", "rut"},
        DataKind.EMAIL: {"email", "correo"},
        DataKind.PHONE: {"phone", "mobile", "telefono"},
        DataKind.ADDRESS: {"street", "street2", "direccion"},
    }
    for kind, names in expected.items():
        assert names <= set(config.fields[kind])
    assert set(config.patterns) == {DataKind.RUT, DataKind.EMAIL, DataKind.PHONE}


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("fields: {rut: [vat]}\npatterns: [address]\n", "no hay patrón de texto para: address"),
        ("fields: {rut: [vat], email: [vat]}\n", "campos repetidos: vat"),
        ("fields: {pasaporte: [doc]}\n", "valor no permitido"),
        ("fields: {rut: [Vat]}\n", "formato inválido"),
        ("patterns: [rut]\n", "falta este campo obligatorio"),
        ("", "falta este campo obligatorio"),
        ("fields: {rut: [vat]}\nfield: x\n", "campo desconocido"),
    ],
)
def test_invalid_config_is_rejected(tmp_path: Path, content: str, message: str) -> None:
    """Un archivo con errores detiene la carga con un mensaje legible."""
    path = tmp_path / "masking.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        load_masking_config(path)


def test_missing_config_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="no existe el archivo"):
        load_masking_config(tmp_path / "no_existe.yaml")


def test_invalid_yaml(tmp_path: Path) -> None:
    path = tmp_path / "masking.yaml"
    path.write_text("fields: [rut\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="no es un YAML válido"):
        load_masking_config(path)


def test_disabled_patterns_are_not_applied() -> None:
    """Sin patrones habilitados, el texto libre no se analiza; los campos sí."""
    detector = SensitiveDataDetector(MaskingConfig(fields={DataKind.EMAIL: ["email"]}))
    assert detector.find_in_text("escribir a ana@example.com") == []
    assert kinds_and_values(detector.find_in_data({"email": "ana@example.com"})) == [
        (DataKind.EMAIL, "ana@example.com")
    ]


# --- RUT en texto libre ------------------------------------------------------------------


@pytest.mark.parametrize(
    "rut",
    [
        "12.345.678-5",  # Con puntos y guion
        "12345678-5",  # Sin puntos
        "123456785",  # Sin puntos ni guion
        "76.000.006-K",  # Dígito verificador K
        "76000006-k",  # K minúscula
        "76.000.000-0",  # Dígito verificador 0
        "1.234.567-4",  # Cuerpo de 7 dígitos
    ],
)
def test_valid_rut_is_detected(detector: SensitiveDataDetector, rut: str) -> None:
    text = f"El cliente con RUT {rut} pidió una cotización."
    findings = detector.find_in_text(text)
    assert kinds_and_values(findings) == [(DataKind.RUT, rut)]
    assert text[findings[0].start : findings[0].end] == rut


@pytest.mark.parametrize(
    "text",
    [
        "RUT 12.345.678-9 con dígito verificador incorrecto",
        "RUT 76.000.006-0 debería terminar en K",
        "RUT 98765432-1 inválido, tampoco es un teléfono",
        "Monto total: $12.345.678",  # Monto con puntos de miles
        "Monto con decimales: 1.234.567,89",
        "Ingreso esperado 12500000 pesos",  # Número de 8 cifras con DV inválido
        "Pedido 1234567890123",  # Número largo
        "Fecha 2026-11-12",
    ],
)
def test_numbers_that_look_like_rut_are_not_detected(
    detector: SensitiveDataDetector, text: str
) -> None:
    assert detector.find_in_text(text) == []


# --- Correos -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "email",
    [
        "ana@example.com",
        "juan.perez@ventas.empresa.cl",  # Subdominio
        "soporte@a.b.c.example.org",  # Varios subdominios
        "compras+crm@mi-empresa.cl",  # Etiqueta con + y guion en el dominio
        "rut12345678-5@example.net",  # Dígitos con forma de RUT dentro del correo
    ],
)
def test_email_is_detected(detector: SensitiveDataDetector, email: str) -> None:
    text = f"Escribir a {email}."  # El punto final no es parte del correo
    assert kinds_and_values(detector.find_in_text(text)) == [(DataKind.EMAIL, email)]


@pytest.mark.parametrize("text", ["usuario@localhost", "precio @ 3 cuotas", "a@b.c"])
def test_text_that_is_not_an_email(detector: SensitiveDataDetector, text: str) -> None:
    assert detector.find_in_text(text) == []


# --- Teléfonos ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phone",
    [
        "+56 9 1234 5678",  # Formato del conjunto de datos de #26
        "+56912345678",
        "+56 9 1234-5678",
        "(+56) 9 1234 5678",
        "0056 9 1234 5678",
        "56 9 1234 5678",
        "+56 2 2345 6789",  # Fijo de Santiago
        "+56 32 234 5678",  # Fijo regional
        "9 1234 5678",  # Celular sin código de país
        "912345678",
        "9-1234-5678",
        "9.1234.5678",
    ],
)
def test_phone_is_detected(detector: SensitiveDataDetector, phone: str) -> None:
    text = f"Llamar al {phone} en la tarde"
    assert kinds_and_values(detector.find_in_text(text)) == [(DataKind.PHONE, phone)]


@pytest.mark.parametrize(
    "text",
    [
        "Cantidad: 5 unidades",
        "Código 8123456789",  # 10 dígitos
        "+56 1 2345 6789",  # Los números chilenos no empiezan con 1
        "Total 9.500.000",
    ],
)
def test_text_that_is_not_a_phone(detector: SensitiveDataDetector, text: str) -> None:
    assert detector.find_in_text(text) == []


# --- Texto con varios datos --------------------------------------------------------------


def test_mixed_text_returns_findings_in_order(detector: SensitiveDataDetector) -> None:
    text = (
        "Contacto: ana@example.com, fono +56 9 8765 4321. Facturar a 76.000.006-K por $1.500.000."
    )
    findings = detector.find_in_text(text, path=("notas",))
    assert kinds_and_values(findings) == [
        (DataKind.EMAIL, "ana@example.com"),
        (DataKind.PHONE, "+56 9 8765 4321"),
        (DataKind.RUT, "76.000.006-K"),
    ]
    assert all(finding.path == ("notas",) for finding in findings)
    assert [text[f.start : f.end] for f in findings] == [f.value for f in findings]


def test_text_without_sensitive_data(detector: SensitiveDataDetector) -> None:
    """Escenario 3 de #17: una respuesta sin datos sensibles no produce hallazgos."""
    data = {"oportunidad": "Soporte anual", "etapa": "ganada", "monto": 12_500_000}
    assert detector.find_in_text("Reunión de seguimiento el lunes") == []
    assert detector.find_in_data(data) == []


def test_finding_repr_hides_the_value(detector: SensitiveDataDetector) -> None:
    """RS-AUD-02: un hallazgo impreso en un log no expone el dato."""
    (finding,) = detector.find_in_text("ana@example.com")
    assert "ana@example.com" not in repr(finding)


# --- Datos estructurados -----------------------------------------------------------------


def test_sensitive_fields_in_nested_data(detector: SensitiveDataDetector) -> None:
    """Se recorren diccionarios y listas; el valor de un campo sensible es sensible completo."""
    data = {
        "clientes": [
            {
                "id": 7,
                "name": "Comercial Los Andes SpA",
                "VAT": "76.000.006-K",  # Mayúsculas en la clave
                "email": "ventas@example.com",
                "phone": "+56 9 1234 5678",
                "mobile": False,  # Campo vacío en Odoo
                "street": "Av. Siempre Viva 742",
                "street2": None,
                "comment": "Llamar a ana@example.org",
            }
        ],
        "total": 1,
    }
    findings = detector.find_in_data(data)
    assert [(f.kind, f.path, f.value) for f in findings] == [
        (DataKind.RUT, ("clientes", 0, "VAT"), "76.000.006-K"),
        (DataKind.EMAIL, ("clientes", 0, "email"), "ventas@example.com"),
        (DataKind.PHONE, ("clientes", 0, "phone"), "+56 9 1234 5678"),
        (DataKind.ADDRESS, ("clientes", 0, "street"), "Av. Siempre Viva 742"),
        (DataKind.EMAIL, ("clientes", 0, "comment"), "ana@example.org"),
    ]
    assert findings[-1].start == len("Llamar a ")


def test_sensitive_field_with_non_matching_value(detector: SensitiveDataDetector) -> None:
    """Por campo no se exige el formato: un RUT mal escrito en ``vat`` igual es sensible."""
    data = {"vat": "CL 12345678", "direccion": "Pasaje 3, casa 12"}
    assert kinds_and_values(detector.find_in_data(data)) == [
        (DataKind.RUT, "CL 12345678"),
        (DataKind.ADDRESS, "Pasaje 3, casa 12"),
    ]


def test_sensitive_field_containing_a_list_or_number(detector: SensitiveDataDetector) -> None:
    """El tipo del campo se hereda a listas anidadas; un número en un campo sensible cuenta."""
    data = {"correo": ["a@example.com", "b@example.com"], "telefono": 912345678, "rut": "  "}
    findings = detector.find_in_data(data)
    assert [(f.kind, f.path, f.value) for f in findings] == [
        (DataKind.EMAIL, ("correo", 0), "a@example.com"),
        (DataKind.EMAIL, ("correo", 1), "b@example.com"),
        (DataKind.PHONE, ("telefono",), "912345678"),
    ]


def test_non_string_keys_and_scalars_are_ignored(detector: SensitiveDataDetector) -> None:
    """Claves no textuales, booleanos y números de campos no sensibles no se marcan."""
    data = {1: "sin datos", "activo": True, "monto": 123456785, "tupla": ("ana@example.com",)}
    assert [(f.kind, f.path) for f in detector.find_in_data(data)] == [
        (DataKind.EMAIL, ("tupla", 0))
    ]


def test_plain_string_is_analyzed_with_patterns(detector: SensitiveDataDetector) -> None:
    assert kinds_and_values(detector.find_in_data("RUT 12.345.678-5")) == [
        (DataKind.RUT, "12.345.678-5")
    ]


# --- Conjunto de datos de #26: cero falsos negativos -------------------------------------


@pytest.fixture(scope="module")
def seed_dataset():
    """Genera en memoria los datos ficticios de ``scripts/seed_odoo.py`` (no usa Odoo)."""
    spec = importlib.util.spec_from_file_location("seed_odoo", SEED_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["seed_odoo"] = module  # dataclasses necesita el módulo registrado
    try:
        spec.loader.exec_module(module)
        return module.build_dataset()
    finally:
        del sys.modules["seed_odoo"]


def test_seed_dataset_fields_have_no_false_negatives(
    detector: SensitiveDataDetector, seed_dataset
) -> None:
    """Los registros de #26, con los nombres de campo de Odoo, se detectan completos."""
    records = [
        {"name": c.name, "vat": c.vat, "email": c.email, "phone": c.phone, "street": c.street}
        for c in seed_dataset.companies
    ] + [
        {"name": c.name, "email": c.email, "phone": c.phone, "function": c.function}
        for c in seed_dataset.contacts
    ]
    found = {(f.path, f.value) for f in detector.find_in_data(records)}
    expected = {
        ((index, key), value)
        for index, record in enumerate(records)
        for key, value in record.items()
        if key in {"vat", "email", "phone", "street"}
    }
    assert expected <= found


def test_seed_dataset_free_text_has_no_false_negatives(
    detector: SensitiveDataDetector, seed_dataset
) -> None:
    """Los RUT, correos y teléfonos de #26 se detectan también dentro de texto libre."""
    expected: list[tuple[DataKind, str]] = []
    for company in seed_dataset.companies:
        expected += [
            (DataKind.RUT, company.vat),
            (DataKind.EMAIL, company.email),
            (DataKind.PHONE, company.phone),
        ]
    for contact in seed_dataset.contacts:
        expected += [(DataKind.EMAIL, contact.email), (DataKind.PHONE, contact.phone)]

    # Una nota por valor, rodeado de texto, y además un texto con todos los valores juntos.
    for kind, value in expected:
        assert kinds_and_values(detector.find_in_text(f"Dato: {value}. Fin")) == [(kind, value)]
    combined = "; ".join(value for _, value in expected)
    assert kinds_and_values(detector.find_in_text(combined)) == expected
