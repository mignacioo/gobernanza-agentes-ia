"""Pruebas de ``scripts/medir_carga_bd.py`` (#109): los escenarios BD-01 a BD-06 corren sobre
una base temporal, con un volumen reducido, y cumplen sus criterios."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest


@pytest.fixture(scope="module")
def carga() -> ModuleType:
    path = Path(__file__).parents[2] / "scripts" / "medir_carga_bd.py"
    spec = importlib.util.spec_from_file_location("medir_carga_bd", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["medir_carga_bd"] = module
    spec.loader.exec_module(module)
    return module


def test_measure_covers_every_scenario_and_passes(carga: ModuleType, tmp_path: Path) -> None:
    results = carga.measure(tmp_path, entries=40, repetitions=3)

    assert {result.id for result in results} == {f"BD-0{n}" for n in range(1, 7)}
    assert all(result.ok for result in results), carga.report(results)


def test_tampering_is_flagged_at_the_altered_entry(carga: ModuleType, tmp_path: Path) -> None:
    results = carga.measure(tmp_path, entries=20, repetitions=1)

    [tamper] = [result for result in results if "Alterar" in result.scenario]
    assert tamper.ok
    assert tamper.value == "entrada señalada: 10"


def test_main_uses_a_temporary_database(
    carga: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """No crea ``data/gateway.db``: trabaja en un directorio temporal que luego borra."""
    monkeypatch.chdir(tmp_path)

    assert carga.main(["--entradas", "20", "--repeticiones", "1"]) == 0
    assert not (tmp_path / "data").exists()
    assert "BD-04" in capsys.readouterr().out


def test_invalid_arguments_are_rejected(carga: ModuleType) -> None:
    with pytest.raises(SystemExit):
        carga.main(["--entradas", "1"])
