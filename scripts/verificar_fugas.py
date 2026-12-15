"""Busca datos sensibles en claro en lo que se envió al modelo (#46, RS-DAT-01, RS-DAT-02).

Recorre ``logs/llm_outbound.jsonl`` (una línea JSON por solicitud al modelo), aplica los
detectores de ``config/masking.yaml`` y reporta cada RUT, correo, teléfono o dirección que
no esté reemplazado por un token de la bóveda (``<RUT_7f3a9c>``). El indicador esperado es
**0 hallazgos**.

Uso, desde la raíz del repositorio::

    uv run python scripts/verificar_fugas.py
    uv run python scripts/verificar_fugas.py --log otra/ruta.jsonl

Termina con código 0 si no hay hallazgos, 1 si los hay y 2 si no puede leer el registro o la
configuración, o si el registro no tiene ninguna solicitud (no hay nada que verificar). El
reporte indica la línea, el tipo de dato y dónde está, **nunca el valor**, para no copiar el
dato filtrado a otro lugar (RS-AUD-02).

Detalles:

- Los textos que son JSON (los resultados de las herramientas) se analizan como estructura,
  para reconocer también los campos sensibles, como la dirección.
- Un valor formado solo por tokens no es un hallazgo; tampoco un patrón que cae dentro de un
  token.
- No se revisan los metadatos de la línea (fecha, proveedor, modelo) ni las firmas opacas del
  proveedor (``thought_signature``), que no contienen texto de la conversación.
"""

import argparse
import json
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from common.config import ConfigError
from gateway.masking.detectors import (
    DEFAULT_MASKING_PATH,
    DataKind,
    DataPath,
    SensitiveDataDetector,
    load_masking_config,
)
from gateway.masking.vault import TOKEN_PATTERN

DEFAULT_LOG = Path("logs/llm_outbound.jsonl")
METADATA_KEYS = frozenset({"timestamp", "provider", "model"})
OPAQUE_KEYS = frozenset({"thought_signature"})


@dataclass(frozen=True)
class Leak:
    """Un dato sensible en claro: línea del registro, tipo y ubicación (sin el valor)."""

    line: int
    kind: DataKind
    path: str


def expand(value: Any) -> Any:
    """Copia de ``value`` sin las claves opacas y con los textos JSON ya interpretados."""
    if isinstance(value, dict):
        return {key: expand(item) for key, item in value.items() if key not in OPAQUE_KEYS}
    if isinstance(value, list):
        return [expand(item) for item in value]
    if isinstance(value, str) and value.lstrip()[:1] in ("{", "["):
        try:
            return expand(json.loads(value))
        except ValueError:
            return value
    return value


def _get(data: Any, path: DataPath) -> Any:
    for key in path:
        data = data[key]
    return data


def _format_path(path: DataPath) -> str:
    text = ""
    for key in path:
        text += f"[{key}]" if isinstance(key, int) else f".{key}"
    return text.lstrip(".") or "(texto)"


def find_leaks(entry: dict[str, Any], detector: SensitiveDataDetector, line: int) -> list[Leak]:
    """Datos sensibles en claro de una línea del registro."""
    data = expand({key: value for key, value in entry.items() if key not in METADATA_KEYS})
    leaks = []
    for finding in detector.find_in_data(data):
        text = _get(data, finding.path)
        if isinstance(text, str):
            tokens = [match.span() for match in TOKEN_PATTERN.finditer(text)]
            if any(start <= finding.start and finding.end <= end for start, end in tokens):
                continue  # Un patrón dentro de un token (sus dígitos hexadecimales)
            if not TOKEN_PATTERN.sub("", finding.value).strip():
                continue  # El campo sensible ya trae solo tokens
        leaks.append(Leak(line, finding.kind, _format_path(finding.path)))
    return leaks


def scan(path: Path, detector: SensitiveDataDetector) -> tuple[int, list[Leak]]:
    """Revisa el registro completo; devuelve las líneas revisadas y los hallazgos.

    Lanza ``ValueError`` si una línea no es JSON.
    """
    lines, leaks = 0, []
    for number, raw in _lines(path):
        try:
            entry = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"{path}, línea {number}: no es JSON válido") from exc
        lines += 1
        leaks += find_leaks(entry if isinstance(entry, dict) else {"_": entry}, detector, number)
    return lines, leaks


def _lines(path: Path) -> Iterator[tuple[int, str]]:
    with path.open(encoding="utf-8") as file:
        for number, raw in enumerate(file, start=1):
            if raw.strip():
                yield number, raw


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="verificar_fugas.py", description=__doc__.split("\n")[0])
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG, help="Registro a revisar.")
    parser.add_argument("--masking", type=Path, default=DEFAULT_MASKING_PATH)
    args = parser.parse_args(argv)

    try:
        detector = SensitiveDataDetector(load_masking_config(args.masking))
        lines, leaks = scan(args.log, detector)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if lines == 0:
        # Un registro vacío no demuestra nada: la demo no llegó a enviar solicitudes al modelo.
        print(f"error: {args.log} no tiene solicitudes; no hay nada que verificar", file=sys.stderr)
        return 2
    for leak in leaks:
        print(f"línea {leak.line}: {leak.kind} en claro en {leak.path}")
    print(f"Solicitudes revisadas: {lines}. Hallazgos: {len(leaks)}.")
    return 1 if leaks else 0


if __name__ == "__main__":
    sys.exit(main())
