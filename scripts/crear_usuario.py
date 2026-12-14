"""Crea o actualiza un usuario del panel en ``config/users.yaml`` (#50).

Pide la contraseña sin mostrarla en pantalla, la cifra con bcrypt y guarda solo el hash. La
contraseña nunca se imprime ni se pasa como argumento (quedaría en el historial de la shell).

Uso::

    uv run python scripts/crear_usuario.py ana.supervisora supervisor
    uv run python scripts/crear_usuario.py pedro.auditor auditor --archivo config/users.yaml
"""

import argparse
import getpass
import sys
from pathlib import Path

from common.config import ConfigError
from panel.settings import DEFAULT_USERS_PATH
from panel.users import Role, check_password_policy, hash_password, save_user


def main(argv: list[str] | None = None, read_password=getpass.getpass) -> int:
    parser = argparse.ArgumentParser(description="Crea o actualiza un usuario del panel.")
    parser.add_argument("usuario", help="nombre en minúsculas, por ejemplo ana.supervisora")
    parser.add_argument("rol", choices=[role.value for role in Role])
    parser.add_argument("--archivo", type=Path, default=DEFAULT_USERS_PATH)
    args = parser.parse_args(argv)

    password = read_password("Contraseña: ")
    try:
        check_password_policy(password)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if read_password("Repite la contraseña: ") != password:
        print("Error: las contraseñas no coinciden", file=sys.stderr)
        return 1

    try:
        save_user(args.archivo, args.usuario, hash_password(password), Role(args.rol))
    except (ConfigError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Usuario {args.usuario} ({args.rol}) guardado en {args.archivo}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
