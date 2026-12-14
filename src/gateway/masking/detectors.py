"""Detectores de datos sensibles: RUT, correo, teléfono y dirección (RS-DAT-01).

Encuentran los datos que deben enmascararse antes de que un resultado llegue al modelo.
Solo detectan: reemplazarlos por tokens es tarea de la bóveda (#45) y del gateway (#46).

Hay dos formas de detección, configuradas en ``config/masking.yaml``:

- **Por campo:** si un diccionario tiene una clave sensible (``vat``, ``email``, ``street``…),
  su valor completo es sensible. Se recorren recursivamente diccionarios y listas.
- **Por patrón:** en el resto de los textos (notas, descripciones) se buscan RUT, correos y
  teléfonos chilenos con expresiones regulares. Los RUT se validan con el dígito verificador
  para no marcar cualquier número de 8 o 9 cifras.

Un ``Finding`` indica qué tipo de dato es, dónde está (``path`` y posición en el texto) y su
valor. El valor no aparece en ``repr`` para que un log de depuración no lo filtre (RS-AUD-02).
"""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from common.config import ConfigError, format_validation_errors
from common.rut import is_valid_rut

DEFAULT_MASKING_PATH = Path("config/masking.yaml")

# Nombres de campo de Odoo: minúsculas, números y guion bajo.
FieldName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$", max_length=64)]

# Ruta de un valor dentro de los datos: claves de diccionario e índices de lista.
# Por ejemplo ("clientes", 0, "email") es data["clientes"][0]["email"].
DataPath = tuple[str | int, ...]


class DataKind(StrEnum):
    """Tipos de dato sensible."""

    RUT = "rut"
    EMAIL = "email"
    PHONE = "phone"
    ADDRESS = "address"


# Separadores admitidos entre grupos de dígitos de un teléfono: espacio, punto o guion.
_SEP = r"[\s.-]?"

EMAIL_PATTERN = re.compile(
    r"(?<![\w.%+-])"  # No empieza a mitad de otra palabra
    r"[\w.%+-]+@"  # Parte local: juan.perez, ventas+crm…
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+"  # Dominio y subdominios: mail.empresa.
    r"[A-Za-z]{2,}"  # Dominio de primer nivel: cl, com…
    r"(?![\w-])"
)

RUT_PATTERN = re.compile(
    r"(?<![\d.,])"  # No es la cola de un número más largo
    r"(?:\d{1,2}(?:\.\d{3}){2}|\d{7,8})"  # Cuerpo con puntos (12.345.678) o sin ellos
    r"-?[\dkK]"  # Guion opcional y dígito verificador
    r"(?![\w]|[.,-]\d)"  # No sigue otro dígito ni un decimal
)

PHONE_PATTERN = re.compile(
    r"(?<![\w+])"
    r"(?:"
    r"\(?(?:\+|00)?56\)?[\s.-]*[2-9](?:" + _SEP + r"\d){8}"  # +56 9 1234 5678, +56 2 2345 6789
    # Celular sin código de país: 9 1234 5678, 912345678. Se excluye la forma de RUT con
    # guion (98765432-1): si su dígito verificador no cuadra, no se marca como teléfono.
    r"|(?!\d{8}-[\dkK](?!\w))9(?:" + _SEP + r"\d){8}"
    r")"
    r"(?![\d]|[.,]\d)"
)

# Orden de prioridad cuando dos patrones se superponen: un correo puede contener dígitos
# con forma de RUT o de teléfono, y un RUT sin puntos puede parecer un celular.
_PATTERNS: dict[DataKind, re.Pattern[str]] = {
    DataKind.EMAIL: EMAIL_PATTERN,
    DataKind.RUT: RUT_PATTERN,
    DataKind.PHONE: PHONE_PATTERN,
}
PATTERN_KINDS = frozenset(_PATTERNS)


class MaskingConfig(BaseModel):
    """Contenido de ``masking.yaml``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    fields: dict[DataKind, list[FieldName]]
    patterns: list[DataKind] = Field(default_factory=list)

    @field_validator("patterns")
    @classmethod
    def only_detectable_patterns(cls, patterns: list[DataKind]) -> list[DataKind]:
        """La dirección no tiene un patrón fiable: solo se detecta por campo."""
        unsupported = sorted(kind for kind in patterns if kind not in PATTERN_KINDS)
        if unsupported:
            raise ValueError(f"no hay patrón de texto para: {', '.join(unsupported)}")
        return patterns

    @model_validator(mode="after")
    def unique_field_names(self) -> Self:
        """Un campo en dos tipos (o repetido) es ambiguo y suele ser un error de edición."""
        names = [name for names in self.fields.values() for name in names]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            raise ValueError(f"campos repetidos: {', '.join(repeated)}")
        return self


@dataclass(frozen=True)
class Finding:
    """Un dato sensible encontrado.

    ``path`` ubica el texto dentro de los datos (vacío si se analizó un texto suelto) y
    ``start``/``end`` delimitan el dato dentro de ese texto, como en ``text[start:end]``.
    """

    kind: DataKind
    path: DataPath
    start: int
    end: int
    value: str = field(repr=False)  # Fuera del repr: no debe terminar en un log


def load_masking_config(path: str | Path = DEFAULT_MASKING_PATH) -> MaskingConfig:
    """Lee y valida el archivo; lanza ``ConfigError`` con un mensaje legible si falla."""
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"{path}: no existe el archivo") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: no es un YAML válido ({exc})") from exc

    try:
        return MaskingConfig.model_validate(raw if raw is not None else {})
    except ValidationError as exc:
        raise ConfigError(format_validation_errors(path, exc)) from exc


class SensitiveDataDetector:
    """Busca datos sensibles en textos y en datos estructurados (diccionarios y listas)."""

    def __init__(self, config: MaskingConfig) -> None:
        self._field_kinds = {
            name.lower(): kind for kind, names in config.fields.items() for name in names
        }
        self._patterns = [
            (kind, pattern) for kind, pattern in _PATTERNS.items() if kind in config.patterns
        ]

    def find_in_text(self, text: str, path: DataPath = ()) -> list[Finding]:
        """Devuelve los datos sensibles de un texto libre, ordenados por posición."""
        findings: list[Finding] = []
        for kind, pattern in self._patterns:
            for match in pattern.finditer(text):
                if kind is DataKind.RUT and not is_valid_rut(match.group()):
                    continue  # Parece RUT, pero el dígito verificador no cuadra
                if any(match.start() < f.end and f.start < match.end() for f in findings):
                    continue  # Ya lo cubre un patrón de mayor prioridad
                findings.append(Finding(kind, path, match.start(), match.end(), match.group()))
        return sorted(findings, key=lambda finding: finding.start)

    def find_in_data(self, data: Any) -> list[Finding]:
        """Devuelve los datos sensibles de una estructura de diccionarios, listas y textos.

        El valor de un campo sensible es sensible completo, incluso si es un número o una
        lista. Los demás textos se analizan con los patrones. Los números de campos no
        sensibles (montos, ids) y los valores vacíos (``False`` o ``None`` en Odoo) se
        ignoran.
        """
        return list(self._walk(data, (), None))

    def _walk(self, value: Any, path: DataPath, kind: DataKind | None) -> Iterator[Finding]:
        """Recorre ``value``; ``kind`` es el tipo heredado de un campo sensible superior."""
        if isinstance(value, Mapping):
            for key, item in value.items():
                field_kind = self._field_kinds.get(key.lower()) if isinstance(key, str) else None
                yield from self._walk(item, (*path, key), field_kind or kind)
        elif isinstance(value, list | tuple):
            for index, item in enumerate(value):
                yield from self._walk(item, (*path, index), kind)
        elif isinstance(value, str):
            if kind is None:
                yield from self.find_in_text(value, path)
            elif value.strip():
                yield Finding(kind, path, 0, len(value), value)
        elif kind is not None and isinstance(value, int | float) and not isinstance(value, bool):
            text = str(value)
            yield Finding(kind, path, 0, len(text), text)
