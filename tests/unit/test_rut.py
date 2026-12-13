"""Pruebas unitarias del RUT chileno (cálculo y validación del dígito verificador)."""

import random

import pytest

from common.rut import (
    COMPANY_RUT_MAX,
    COMPANY_RUT_MIN,
    check_digit,
    format_rut,
    generate_company_rut,
    is_valid_rut,
)


# Casos calculados a mano con el algoritmo módulo 11. Incluyen los dos casos especiales:
# resultado 10 (DV "K") y resultado 11 (DV "0").
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (12_345_678, "5"),
        (11_111_111, "1"),
        (76_000_006, "K"),
        (76_000_000, "0"),
    ],
)
def test_check_digit(body: int, expected: str) -> None:
    """El DV calculado coincide con el esperado, incluidos los casos "K" y "0"."""
    assert check_digit(body) == expected


def test_check_digit_rejects_non_positive_body() -> None:
    """Un cuerpo cero o negativo no es un RUT."""
    with pytest.raises(ValueError):
        check_digit(0)


def test_format_rut() -> None:
    """El formato usa puntos de miles y guion antes del DV."""
    assert format_rut(12_345_678) == "12.345.678-5"
    assert format_rut(76_000_006) == "76.000.006-K"


@pytest.mark.parametrize("rut", ["12.345.678-5", "12345678-5", "123456785", "76.000.006-k"])
def test_is_valid_rut_accepts_common_formats(rut: str) -> None:
    """Se aceptan RUT con o sin puntos y guion, y con "k" minúscula."""
    assert is_valid_rut(rut)


@pytest.mark.parametrize("rut", ["12.345.678-4", "76.000.006-0", "", "-5", "abc-5", "0-0"])
def test_is_valid_rut_rejects_invalid(rut: str) -> None:
    """Un DV equivocado o un texto que no es RUT se rechaza sin lanzar errores."""
    assert not is_valid_rut(rut)


def test_generated_ruts_are_valid_and_in_company_range() -> None:
    """Criterio de aceptación: todos los RUT generados son válidos."""
    # Semilla fija: la prueba es reproducible. "noqa: S311" silencia el aviso de ruff de
    # que random no sirve para criptografía: aquí solo genera datos ficticios.
    rng = random.Random(42)  # noqa: S311
    for _ in range(1_000):  # "_": variable que no se usa, solo se repite 1000 veces
        rut = generate_company_rut(rng)
        assert is_valid_rut(rut)
        body = int(rut.split("-")[0].replace(".", ""))
        assert COMPANY_RUT_MIN <= body <= COMPANY_RUT_MAX


def test_same_seed_generates_same_ruts() -> None:
    """Con la misma semilla se obtienen los mismos RUT (datos reproducibles)."""

    def generate(seed: int) -> list[str]:
        rng = random.Random(seed)  # noqa: S311
        # Comprensión de lista: genera 5 RUT seguidos con el mismo generador.
        return [generate_company_rut(rng) for _ in range(5)]

    assert generate(7) == generate(7)
    assert generate(7) != generate(8)  # Otra semilla da otros RUT
