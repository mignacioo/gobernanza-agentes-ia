"""RUT chileno: cálculo y validación del dígito verificador (módulo 11).

El RUT tiene un cuerpo numérico y un dígito verificador (DV) que se calcula a partir del
cuerpo. El DV permite detectar errores de tipeo: si se cambia un número, el DV deja de
coincidir. Odoo (localización ``l10n_cl``) rechaza clientes con un RUT cuyo DV no
cuadra, por eso los datos ficticios deben generarse con un DV correcto.

Ejemplo: el cuerpo ``12345678`` tiene DV ``5``, así que el RUT es ``12.345.678-5``.
"""

import random

COMPANY_RUT_MIN = 76_000_000
COMPANY_RUT_MAX = 77_999_999


def check_digit(body: int) -> str:
    """Calcula el digito verificador de un cuerpo de RUT con el algoritmo módulo 11."""
    if body <= 0:
        raise ValueError("El cuerpo del RUT debe ser un numero entero positivo.")

    total = 0
    factor = 2

    for digit in reversed(str(body)):
        total += int(digit) * factor
        factor = 2 if factor == 7 else factor + 1

    result = 11 - total % 11
    if result == 11:
        return "0"
    if result == 10:
        return "K"
    return str(result)


def format_rut(body: int) -> str:
    """Devuelve el RUT con puntos, guión y DV"""

    with_dots = f"{body:,}".replace(",", ".")
    return f"{with_dots}-{check_digit(body)}"


def is_valid_rut(rut: str) -> bool:
    """Indica si un RUT escrito como texto tiene el dígito verificador correcto."""

    clean = rut.replace(".", "").replace("-", "").strip().upper()
    body, digit = clean[:-1], clean[-1:]
    if not body.isdigit() or int(body) <= 0:
        return False
    return check_digit(int(body)) == digit


def generate_company_rut(rng: random.Random) -> str:
    """Genera un RUT de empresa ficticio con DV válido, ya formateado.
    Recibe un generador aleatorio (``random.Random``) en vez de usar el global, para que
    quien lo llama controle la semilla y los RUT sean siempre los mismos en cada carga."""

    body = rng.randint(COMPANY_RUT_MIN, COMPANY_RUT_MAX)  #  randint incluye ambos extremos
    return format_rut(body)
